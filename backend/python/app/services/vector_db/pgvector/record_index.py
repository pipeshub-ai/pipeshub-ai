"""The record index on PostgreSQL: document v2's fenced writer (``app.services.vector_db.record_index.IndexWriterV2``).

One row per record in ``retrieval.record_index_v2`` (``backend/db/versions/retrieval/0015_record_index_v2.sql``). The
attribute part is spread over columns a reader filters on (``fence``, ``doc_hash``, ``tombstone``, ``deleted_at``,
``attr_kw``, ``attr_present``), ``attrs`` (the typed values by key, for path queries over numbers and dates) and
``part`` (the rest of the closed attribute field set, as written). The scope part is ``scope``: set when the row is
inserted and by the scope writers, never by an attribute write.

A page is read once for the ids already present (the absent ones need a scope part from ``insert_scope``), then
written in one unit: its existing rows are locked in record-id order (so overlapping pages queue instead of
deadlocking), then one ``INSERT … ON CONFLICT … DO UPDATE … WHERE fence <`` statement writes it. The refusal of a stale
write is the store's, in that statement, so it holds against any concurrent writer. The ids the statement did not
write are read back in the same unit only to say why: present means refused by the fence (superseded), absent means
removed since the page was read (unproven). A hard delete is the same statement with the tombstone's attribute part at
``MAX_FENCE``, which no later fence reaches.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from app.core.db.errors import DbTimeout, RetryableConflict
from app.services.vector_db.pgvector.scope import catalog_scope, org_scope
from app.services.vector_db.record_index import (
    ATTR_DATE_FIELD,
    ATTR_KW_FIELD,
    ATTR_NUM_FIELD,
    ATTRIBUTE_PART_FIELDS,
    DELETED_AT_FIELD,
    DOC_HASH_FIELD,
    ELEMENT_KEY,
    ELEMENT_VALUE,
    FENCE_FIELD,
    KW_SEPARATOR,
    MAX_FENCE,
    ORG_FIELD,
    RECORD_ID_FIELD,
    TOMBSTONE_FIELD,
    FencedWriteOutcome,
    IndexDocumentV2,
    IndexWriterV2,
    InsertScope,
    StartupCheck,
    VersionRow,
    WriterCapabilities,
    empty_attribute_part,
    latest_per_record,
)
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.core.db import KernelDB, Tx

logger = create_logger("pgvector_record_index")

TABLE = "retrieval.record_index_v2"
CONNECTOR_FIELD = "connectorId"
ATTR_PRESENT_FIELD = "attr_present"
#: Records per statement. A feed page is 100; a full-pass page may be larger and is split.
PG_WRITE_BATCH = 500
#: Rows per delete statement of a purge or a tombstone collection, so no transaction holds an org's rows at once.
PG_DELETE_BATCH = 5_000

#: Attribute fields with a column of their own; the others are kept in ``part`` as written.
_COLUMN_FIELDS = frozenset({FENCE_FIELD, DOC_HASH_FIELD, TOMBSTONE_FIELD, DELETED_AT_FIELD, ATTR_KW_FIELD, ATTR_PRESENT_FIELD})
_PART_FIELDS = tuple(f for f in ATTRIBUTE_PART_FIELDS if f not in _COLUMN_FIELDS)

_ROWS = ("jsonb_to_recordset($2::jsonb) AS n(record_id text, connector_id text, fence bigint, doc_hash text, tombstone boolean, "
         "deleted_at bigint, attr_kw text[], attr_present text[], attrs jsonb, part jsonb, scope jsonb)")
_SET = ("fence = {s}.fence, doc_hash = {s}.doc_hash, tombstone = {s}.tombstone, deleted_at = {s}.deleted_at, "
        "attr_kw = {s}.attr_kw, attr_present = {s}.attr_present, attrs = {s}.attrs, part = {s}.part")
_APPLIES = "(t.fence < {s}.fence OR (t.fence = {s}.fence AND t.doc_hash IS DISTINCT FROM {s}.doc_hash AND $3))"
# Only the stored document's connector writes its attribute part; a hard-delete tombstone is written whatever it holds.
_SAME = f"(t.connector_id = {{s}}.connector_id OR {{s}}.fence = {MAX_FENCE})"
# A write for another connector at the stored fence or a later one takes the document over (``IndexWriterV2``).
_TAKES_OVER = f"(t.connector_id <> {{s}}.connector_id AND t.fence <> {MAX_FENCE} AND {{s}}.fence <> {MAX_FENCE} AND t.fence <= {{s}}.fence)"

# Rows with a scope part are inserted when absent, or replace a document another connector holds (the take-over arm,
# which runs first and keeps its rows out of the insert arm); rows without one (present when the page was read) are only
# updated. Every other arm refuses a fence that is not higher (or, with repair, an equal fence whose hash differs), and a
# row another connector holds. Rows are taken in record-id order, so two writers whose pages overlap lock them in one
# order. The update arms name their record ids as an array so the primary key is probed on both columns: joined on the
# CTE alone, a stale estimate for a new org planned a scan of every row of the org per statement.
_WRITE = (
    "/* pipeshub:record_index_v2.write */ "
    f"WITH n AS (SELECT * FROM {_ROWS} ORDER BY record_id), "
    f"tk AS (UPDATE {TABLE} AS t SET {_SET.format(s='n')}, connector_id = n.connector_id, scope = n.scope FROM n "
    "WHERE n.scope IS NOT NULL AND t.org_id = $1 AND t.record_id = n.record_id "
    "AND t.record_id = ANY(ARRAY(SELECT record_id FROM n WHERE scope IS NOT NULL)) "
    f"AND {_TAKES_OVER.format(s='n')} "
    "RETURNING t.record_id, true AS inserted), "
    f"ins AS (INSERT INTO {TABLE} AS t (org_id, record_id, connector_id, fence, doc_hash, tombstone, deleted_at, "
    "attr_kw, attr_present, attrs, part, scope) "
    "SELECT $1, record_id, connector_id, fence, doc_hash, tombstone, deleted_at, attr_kw, attr_present, attrs, part, scope "
    "FROM n WHERE scope IS NOT NULL AND record_id NOT IN (SELECT record_id FROM tk) ORDER BY record_id "
    f"ON CONFLICT (org_id, record_id) DO UPDATE SET {_SET.format(s='EXCLUDED')} "
    f"WHERE {_APPLIES.format(s='EXCLUDED')} AND {_SAME.format(s='EXCLUDED')} "
    "RETURNING t.record_id, (t.xmax = 0) AS inserted), "
    f"upd AS (UPDATE {TABLE} AS t SET {_SET.format(s='n')} FROM n "
    "WHERE n.scope IS NULL AND t.org_id = $1 AND t.record_id = n.record_id "
    "AND t.record_id = ANY(ARRAY(SELECT record_id FROM n WHERE scope IS NULL)) "
    f"AND {_APPLIES.format(s='n')} AND {_SAME.format(s='n')} "
    "RETURNING t.record_id, false AS inserted) "
    "SELECT record_id, inserted FROM tk UNION ALL SELECT record_id, inserted FROM ins UNION ALL SELECT record_id, inserted FROM upd"
)
_PRESENT = (f"/* pipeshub:record_index_v2.present */ SELECT record_id, connector_id, fence FROM {TABLE} "
            "WHERE org_id = $1 AND record_id = ANY($2::text[])")
# The write statement's two arms take row locks in plan order, not record-id order: two writers whose pages overlap
# would wait on each other. Every write takes its page's existing rows first, in record-id order; rows it inserts are
# inserted in record-id order after that.
_LOCK = (f"/* pipeshub:record_index_v2.lock */ SELECT record_id FROM {TABLE} WHERE org_id = $1 AND record_id = ANY($2::text[]) "
         "ORDER BY record_id FOR UPDATE")
_READ = (f"/* pipeshub:record_index_v2.read */ SELECT record_id, connector_id, fence, doc_hash, tombstone, deleted_at, attr_kw, "
         f"attr_present, part, scope FROM {TABLE} WHERE org_id = $1 AND record_id = ANY($2::text[])")
_VERSIONS = (f"/* pipeshub:record_index_v2.versions */ SELECT record_id, connector_id, fence, doc_hash, tombstone FROM {TABLE} "
             "WHERE org_id = $1 AND ($2::text IS NULL OR connector_id = $2) AND record_id > $3 ORDER BY record_id LIMIT $4")
_HOLDS = (f"/* pipeshub:record_index_v2.holds_any */ SELECT EXISTS (SELECT 1 FROM {TABLE} WHERE org_id = $1 "
          "AND ($2::text IS NULL OR connector_id = $2))")
# The connector is checked again on the row deleted: a row another connector took over while this statement waited on
# its lock still matches the subquery's snapshot, and is that connector's document now.
_PURGE = (f"/* pipeshub:record_index_v2.purge */ DELETE FROM {TABLE} WHERE org_id = $1 "
          "AND ($2::text IS NULL OR connector_id = $2) AND record_id IN "
          f"(SELECT record_id FROM {TABLE} WHERE org_id = $1 AND ($2::text IS NULL OR connector_id = $2) LIMIT $3)")
_COLLECT = (f"/* pipeshub:record_index_v2.collect */ DELETE FROM {TABLE} WHERE org_id = $1 AND record_id IN "
            f"(SELECT record_id FROM {TABLE} WHERE org_id = $1 AND connector_id = $2 AND tombstone AND fence = $3 "
            "AND deleted_at < $4 ORDER BY deleted_at LIMIT $5)")
# What is left of the call's write deadline bounds each statement of the write unit and its commit's lock wait (the server
# turns statement_timeout off for COMMIT, so lock_timeout is the commit's bound).
_BOUND = "/* pipeshub:record_index_v2.bound */ SELECT set_config('statement_timeout', $1, true), set_config('lock_timeout', $1, true)"
_EXISTS = "/* pipeshub:record_index_v2.exists */ SELECT to_regclass('retrieval.record_index_v2') IS NOT NULL"


def keyword_terms(param: int) -> str:
    """The one form of a keyword equality or terms filter: an overlap with ``attr_kw`` (GIN), never a path over
    ``attrs`` (a 10,000-value terms filter over ``attrs`` took seconds at a million rows). ``$param`` is ``key=value``
    terms as ``text[]``."""
    return f"attr_kw && ${int(param)}::text[]"


def typed_values(attributes: Mapping[str, Any]) -> dict[str, dict[str, list[Any]]]:
    """The attribute part's values by key: ``{"k": {key: [keyword]}, "n": {key: [number]}, "d": {key: [epoch ms]}}``.

    Built from the same fields as ``attr_kw``, so a keyword filter over ``attrs`` and one over ``attr_kw`` agree."""
    out: dict[str, dict[str, list[Any]]] = {"k": {}, "n": {}, "d": {}}
    for term in attributes.get(ATTR_KW_FIELD) or ():
        key, sep, value = str(term).partition(KW_SEPARATOR)
        if sep:
            out["k"].setdefault(key, []).append(value)
    for slot, name in (("n", ATTR_NUM_FIELD), ("d", ATTR_DATE_FIELD)):
        for element in attributes.get(name) or ():
            out[slot].setdefault(str(element[ELEMENT_KEY]), []).append(element[ELEMENT_VALUE])
    return out


def _row(doc: IndexDocumentV2, scope: Mapping[str, Any] | None) -> dict[str, Any]:
    a = doc.attributes
    return {
        "record_id": doc.record_id, "connector_id": doc.connector_id, "fence": int(a[FENCE_FIELD]),
        "doc_hash": a[DOC_HASH_FIELD], "tombstone": a[TOMBSTONE_FIELD], "deleted_at": a[DELETED_AT_FIELD],
        "attr_kw": a[ATTR_KW_FIELD], "attr_present": a[ATTR_PRESENT_FIELD], "attrs": typed_values(a),
        "part": {f: a[f] for f in _PART_FIELDS}, "scope": None if scope is None else dict(scope),
    }


def _json(value: object) -> Any:  # noqa: ANN401
    return json.loads(value) if isinstance(value, str) else value


def _document(org_id: str, row: Mapping[str, Any]) -> dict[str, Any]:
    part = _json(row["part"]) or {}
    doc: dict[str, Any] = dict(_json(row["scope"]) or {})
    doc.update({ORG_FIELD: org_id, RECORD_ID_FIELD: row["record_id"], CONNECTOR_FIELD: row["connector_id"]})
    doc.update({f: part.get(f) for f in _PART_FIELDS})
    doc.update({
        FENCE_FIELD: row["fence"], DOC_HASH_FIELD: row["doc_hash"], TOMBSTONE_FIELD: row["tombstone"],
        DELETED_AT_FIELD: row["deleted_at"],
        ATTR_KW_FIELD: None if row["attr_kw"] is None else list(row["attr_kw"]),
        ATTR_PRESENT_FIELD: None if row["attr_present"] is None else list(row["attr_present"]),
    })
    return doc


def takes_over(stored: tuple[str, int], d: IndexDocumentV2) -> bool:
    """Whether ``d`` replaces a stored document held by ``stored`` = (connector, fence) whole (``IndexWriterV2``)."""
    connector_id, fence = stored
    return connector_id != d.connector_id and fence != MAX_FENCE and d.fence != MAX_FENCE and fence <= d.fence


def tombstone(org_id: str, connector_id: str, record_id: str, deleted_at_ms: int) -> IndexDocumentV2:
    attributes = empty_attribute_part()
    attributes.update({FENCE_FIELD: MAX_FENCE, DOC_HASH_FIELD: "", TOMBSTONE_FIELD: True, DELETED_AT_FIELD: int(deleted_at_ms)})
    return IndexDocumentV2(org_id, record_id, connector_id, attributes)


async def _no_scope(org_id: str, connector_id: str, record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]:
    """A tombstone written where no document was carries no scope part: nothing reads or stamps it."""
    return {rid: {} for rid in record_ids}


class PgRecordIndexWriter(IndexWriterV2):
    """Document v2 on PostgreSQL. ``db`` is the pgvector provider's database; every call names its org."""

    def __init__(self, db: KernelDB) -> None:
        self._db = db

    def capabilities(self) -> WriterCapabilities:
        return WriterCapabilities(serves_readers=False, conditional_upsert=True, write_deadline_s=self.write_deadline_s)

    async def ensure_collection(self) -> StartupCheck:
        async def exists(tx: Tx) -> bool:
            return bool(await tx.fetchval(_EXISTS))

        with catalog_scope():
            if await self._db.run(exists):
                return StartupCheck(ok=True)
        logger.warning("record_index.v2.unsupported", extra={"store": "pgvector", "reason": "schema_not_migrated"})
        return StartupCheck(ok=False, reason="schema_not_migrated")

    async def upsert_attributes_fenced(self, docs: Sequence[IndexDocumentV2], *, insert_scope: InsertScope,
                                       repair: bool = False) -> FencedWriteOutcome:
        outcome = FencedWriteOutcome()
        deadline = time.monotonic() + self.write_deadline_s
        by_org: dict[str, list[IndexDocumentV2]] = {}
        for d in docs:
            by_org.setdefault(d.org_id, []).append(d)
        for org_id, group in by_org.items():
            latest = latest_per_record(group)
            for i in range(0, len(latest), PG_WRITE_BATCH):
                await self._write(org_id, latest[i:i + PG_WRITE_BATCH], insert_scope, outcome, repair=repair,
                                  deadline=deadline)
        return outcome

    async def delete_fenced(self, org_id: str, connector_id: str, record_ids: Sequence[str], *,
                            deleted_at_ms: int) -> FencedWriteOutcome:
        docs = [tombstone(org_id, connector_id, rid, deleted_at_ms) for rid in dict.fromkeys(record_ids)]
        return await self.upsert_attributes_fenced(docs, insert_scope=_no_scope)

    async def _write(self, org_id: str, docs: list[IndexDocumentV2], insert_scope: InsertScope,
                     outcome: FencedWriteOutcome, *, repair: bool, deadline: float) -> None:
        ids = [d.record_id for d in docs]

        async def present(tx: Tx) -> dict[str, tuple[str, int]]:
            return {r["record_id"]: (r["connector_id"], int(r["fence"])) for r in await tx.fetch(_PRESENT, org_id, ids)}

        with org_scope(org_id):
            held = await self._db.run(present)
        scopes: dict[str, Mapping[str, Any]] = {}
        absent_by_connector: dict[str, list[str]] = {}
        for d in docs:
            if d.record_id not in held or takes_over(held[d.record_id], d):
                absent_by_connector.setdefault(d.connector_id, []).append(d.record_id)
        for connector_id, absent in absent_by_connector.items():
            answer = await insert_scope(org_id, connector_id, absent)
            scopes.update({rid: answer[rid] for rid in absent if rid in answer})
        # An absent record its scope answer left out is not written: it cannot be inserted without a scope part.
        rows = [_row(d, scopes.get(d.record_id)) for d in docs if d.record_id in held or d.record_id in scopes]
        payload = json.dumps(rows, separators=(",", ":"))

        by_id = {d.record_id: d for d in docs}

        class _PastDeadline(Exception):
            pass

        async def bound(tx: Tx) -> None:
            if (left_ms := int((deadline - time.monotonic()) * 1000)) <= 0:
                raise _PastDeadline
            await tx.fetchval(_BOUND, str(left_ms))

        async def write(tx: Tx) -> tuple[list[Any], set[str]]:
            await bound(tx)
            await tx.fetch(_LOCK, org_id, [r["record_id"] for r in rows])
            await bound(tx)
            applied = await tx.fetch(_WRITE, org_id, payload, repair)
            await bound(tx)
            done = {r["record_id"] for r in applied}
            missed = [r["record_id"] for r in rows if r["record_id"] not in done]
            stored = await tx.fetch(_PRESENT, org_id, missed) if missed else []
            # A refusal by the fence is proof; a document another connector holds that this write would take over once it
            # has that connector's scope part (it moved there since the page was read) is not.
            still = {r["record_id"] for r in stored
                     if not takes_over((r["connector_id"], int(r["fence"])), by_id[r["record_id"]])}
            return applied, still

        try:
            with org_scope(org_id):
                applied, still_present = await self._db.run(write, write=True)
        except (DbTimeout, RetryableConflict, _PastDeadline):
            # Another page held these rows past the lock wait, deadlock retries ran out, or the write deadline passed:
            # nothing was written, and the projector writes the page again.
            outcome.unproven.update(ids)
            logger.info("record_index.v2.write_contended", extra={"store": "pgvector", "org_id": org_id, "documents": len(ids)})
            return
        for r in applied:
            outcome.written.add(r["record_id"])
            if r["inserted"]:
                outcome.inserted.add(r["record_id"])
        for rid in ids:
            if rid in outcome.written:
                continue
            # Refused by the fence: the stored document is this write or a later one. Gone since the page was read
            # (a purge), or absent with no scope part: nothing proves it either way.
            (outcome.superseded if rid in still_present else outcome.unproven).add(rid)
        logger.debug("record_index.v2.write", extra={
            "store": "pgvector", "org_id": org_id, "documents": len(ids), "written": len(applied),
            "inserted": sum(1 for r in applied if r["inserted"]), "superseded": len(still_present)})

    async def purge(self, org_id: str, connector_id: str | None) -> int:
        return await self._delete_batches(org_id, _PURGE, org_id, connector_id)

    async def collect_tombstones(self, org_id: str, connector_id: str, *, deleted_before_ms: int, limit: int) -> int:
        async def collect(tx: Tx) -> str:
            return await tx.execute(_COLLECT, org_id, connector_id, MAX_FENCE, int(deleted_before_ms), int(limit))

        with org_scope(org_id):
            return _count(await self._db.run(collect, write=True))

    async def _delete_batches(self, org_id: str, sql: str, *args: object) -> int:
        total = 0
        while True:
            async def delete(tx: Tx) -> str:
                return await tx.execute(sql, *args, PG_DELETE_BATCH)

            with org_scope(org_id):
                n = _count(await self._db.run(delete, write=True))
            total += n
            if n < PG_DELETE_BATCH:
                return total

    async def read(self, org_id: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        async def read(tx: Tx) -> list[Any]:
            return await tx.fetch(_READ, org_id, list(dict.fromkeys(record_ids)))

        with org_scope(org_id):
            rows = await self._db.run(read)
        return {r["record_id"]: _document(org_id, r) for r in rows}

    async def versions(self, org_id: str, connector_id: str | None, *, after: str | None, limit: int) -> list[VersionRow]:
        async def page(tx: Tx) -> list[Any]:
            return await tx.fetch(_VERSIONS, org_id, connector_id, after or "", int(limit))

        # Planned for its arguments every time: a generic plan of a keyset listing reads far more than it returns.
        with org_scope(org_id):
            rows = await self._db.run(page, custom_plan=True)
        return [VersionRow(r["record_id"], int(r["fence"]), r["doc_hash"] or "", bool(r["tombstone"]), r["connector_id"] or "")
                for r in rows]

    async def holds_any(self, org_id: str, connector_id: str | None) -> bool:
        async def holds(tx: Tx) -> bool:
            return bool(await tx.fetchval(_HOLDS, org_id, connector_id))

        with org_scope(org_id):
            return await self._db.run(holds)


def _count(status: str) -> int:
    """The row count of a command tag (``DELETE 12``)."""
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (ValueError, AttributeError):
        return 0
