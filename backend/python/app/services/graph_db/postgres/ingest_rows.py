"""``IngestRows`` on PostgreSQL: the typed tables of ``backend/db/versions/ingest``, and the source's counters on its app node.

Every statement names its org and runs in a unit of the bound org, so row-level security holds it too. A call inside ``tx``
uses that transaction's connection and never takes a second one.
"""
from __future__ import annotations

import json
from dataclasses import asdict, fields
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.custom_source.model import LedgerRow, SourceState
from app.core.db.errors import SerializationConflict
from app.core.org_context import current_org_id
from app.services.graph_db.ingest_rows import (
    DELTAS,
    TOTALS,
    DetailsRow,
    ExplicitTransactionsRequired,
    Page,
    SessionRow,
    UploadRow,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from app.core.db import Tx
    from app.services.graph_db.ingest_rows import Due, RowKey, UploadState
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

_LEDGER_COLS = tuple(f.name for f in fields(LedgerRow))
_UPLOAD_COLS = tuple(f.name for f in fields(UploadRow))
_SESSION_COLS = tuple(f.name for f in fields(SessionRow))
_UPLOAD_FIELDS = frozenset(_UPLOAD_COLS) - {"org_id", "connector_id", "upload_id", "owner_id", "state"}
_JSON_COLS = ("access_clients", "content_clients")

_SELECT_LEDGER = f"SELECT {', '.join(_LEDGER_COLS)} FROM ingest.ingest_ledger"
_SELECT_UPLOADS = f"SELECT {', '.join(_UPLOAD_COLS)} FROM ingest.ingest_uploads"

_SAVE_ROWS = """/* pipeshub:ingest.save_rows */ WITH u AS (UPDATE ingest.ingest_ledger l SET ({cols}) = ROW({values})
    FROM jsonb_populate_recordset(NULL::ingest.ingest_ledger, $2::jsonb) x
    WHERE l.org_id = $1 AND l.id = ANY($3::text[]) AND l.id = x.id AND l.connector_id = x.connector_id RETURNING 1)
    SELECT count(*) FROM u""".format(
    cols=", ".join(c for c in _LEDGER_COLS if c not in ("org_id", "connector_id", "id")),
    # A round never goes back, whatever the row saved was read from: a full sync takes a lower one as not sent.
    values=", ".join(
        "greatest(x.round, l.round)" if c == "round" else f"x.{c}"
        for c in _LEDGER_COLS if c not in ("org_id", "connector_id", "id")
    ),
)

_TOUCH = """/* pipeshub:ingest.touch_source */ UPDATE graph.nodes n SET doc = n.doc
    || jsonb_build_object('ingestSeq', coalesce((n.doc->>'ingestSeq')::numeric, 0) + 1)
    || coalesce((SELECT jsonb_object_agg(d.key, coalesce((n.doc->>d.key)::numeric, 0) + d.value::numeric) FROM jsonb_each_text($4::jsonb) d), '{}')
    || CASE WHEN $5::jsonb = '{}'::jsonb THEN '{}'::jsonb ELSE jsonb_build_object('ingestTotals',
        CASE WHEN jsonb_typeof(n.doc->'ingestTotals') = 'object' THEN n.doc->'ingestTotals' ELSE '{}'::jsonb END
        || (SELECT jsonb_object_agg(d.key, coalesce((n.doc->'ingestTotals'->>d.key)::numeric, 0) + d.value::numeric) FROM jsonb_each_text($5::jsonb) d)) END
    WHERE n.org_id = $1 AND n.coll = $2 AND n.id = $3 RETURNING n.doc"""
_COUNTERS = {"removing_lists": "removingLists", "removals_left": "removalsLeft", "round": "ingestRound"}

# what a due list holds, and what it is ordered by
_DUE = {
    "deleting": ("state = 'deleting'", "due_since"),
    "list_job": ("list_job IS NOT NULL", "due_since"),
    "move": ("(pending_container IS NOT NULL OR pending_parent IS NOT NULL)", "due_since"),
    "retry": ("retry_at IS NOT NULL", "retry_at"),
}
_USES_ALL = "(combine = 'all' OR pending_combine = 'all') AND state NOT IN ('deleted', 'swept')"

# The source of rows named by id: written so that no index on the source's columns can serve it, or a planner without
# statistics reads every row of the source to find the ids. The primary key answers.
_OF_SOURCE = "connector_id || '' = $2"

# Directly under any of the rows $3, by the ledger alone: the pending place while one is set, else the current one. $4 is
# the cursor and $5 how many each index seek may answer, so a page costs the same however much a container holds.
_KIDS = """/* pipeshub:ingest.child_ids */ WITH up AS MATERIALIZED (SELECT l.entity, l.external_id FROM unnest($3::text[]) w(id)
        CROSS JOIN LATERAL (SELECT entity, external_id FROM ingest.ingest_ledger
            WHERE org_id = $1 AND connector_id || '' = $2 AND id = w.id LIMIT 1) l),
    kids AS ({arms})
    SELECT DISTINCT id FROM kids ORDER BY id LIMIT $5"""
_LINKED = "pending_container IS NULL AND pending_parent IS NULL"
_ARMS = tuple(f"""SELECT k.id FROM up CROSS JOIN LATERAL (SELECT id FROM ingest.ingest_ledger
        WHERE org_id = $1 AND connector_id = $2 AND {column} = up.external_id AND id > $4 AND state IN ('live', 'deleting') AND {extra}
        ORDER BY id LIMIT $5) k WHERE {above}""" for column, extra, above in (
    ("pending_container", "true", "up.entity = 'container'"),
    ("pending_parent", "entity = up.entity", "true"),
    ("container", _LINKED, "up.entity = 'container'"),
    ("parent", f"entity = up.entity AND {_LINKED}", "true"),
))
_CHILD_IDS = _KIDS.format(arms=" UNION ALL ".join(f"({arm})" for arm in _ARMS))

# The rows $3 of one source, one primary key seek each (see _OF_SOURCE)
_BY_ID = f"""SELECT l.* FROM unnest($3::text[]) w(id) CROSS JOIN LATERAL (
    {_SELECT_LEDGER} WHERE org_id = $1 AND {_OF_SOURCE} AND id = w.id LIMIT 1) l"""
_READ_ROWS = f"/* pipeshub:ingest.read_rows */ {_BY_ID}"
_ANCESTOR_START = f"/* pipeshub:ingest.ancestor_start */ {_BY_ID}"

# in the order a source or an org is emptied
_TABLES = ("ingest_waiting", "ingest_uploads", "ingest_sessions", "ingest_details", "ingest_ledger")
# what names a row within one org
_KEYS = {"ingest_waiting": ("entry_id", "address"), "ingest_uploads": ("upload_id",), "ingest_sessions": ("connector_id", "session_id"),
         "ingest_details": ("id",), "ingest_ledger": ("id",)}
# A page of rows to delete. The table's statistics may know nothing of the org or of the source, and what a page reads should not
# depend on them: the page is a walk in key order (for a source, of the index that starts with what the statement filters on),
# its keys are read into arrays, and the delete seeks them. "key IN (SELECT ... LIMIT)" is a join instead, which the planner
# may run as one scan of the org's rows for each key. The page stays bounded, for a source and for an org erase, when the walk
# may not be replaced by a sort (_NO_SORT).


def _a_page(name: str, table: str, key: tuple[str, ...], outer: str, where: str, order: str) -> str:
    """The statement that deletes the first $2 rows of ``where`` by ``order``, among those of ``outer``, and counts them."""
    columns = ", ".join(key)
    page = f"SELECT {columns} FROM ingest.{table} WHERE {where} ORDER BY {order} LIMIT $2"
    if len(key) == 1:
        read, condition = "", f"{columns} = ANY(ARRAY({page}))"
    else:
        # the arrays give the primary key's columns something to seek; the last key of the page keeps it to the page
        read = f"p AS MATERIALIZED ({page}), "
        seeks = "".join(f"{c} = ANY(ARRAY(SELECT {c} FROM p)) AND " for c in key if c != "address")
        backwards = ", ".join(f"{c} DESC" for c in key)
        condition = f"{seeks}({columns}) <= (SELECT {columns} FROM p ORDER BY {backwards} LIMIT 1)"
    return (f"/* pipeshub:ingest.{name}_{table} */ WITH {read}d AS (DELETE FROM ingest.{table} WHERE {outer} AND {condition} RETURNING 1) "
            "SELECT count(*) FROM d")


def _of_a_source(table: str) -> str:
    # A range, not "=": only an index that is in connector_id order can then walk it without a sort.
    where = "org_id = $1 AND connector_id >= $3 AND connector_id <= $3"
    key = _KEYS[table][-1:] if table == "ingest_sessions" else _KEYS[table]
    walk = ", ".join(key)
    if table == "ingest_ledger":
        # the ledger's walk index is for statements that name its column (see the revision that creates it); "IS NOT NULL" would
        # be dropped from the statement, the column being NOT NULL
        where, walk = f"{where} AND entity >= ''", "entity, id"
    return _a_page("delete_source", table, key, "org_id = $1 AND connector_id = $3", where, f"connector_id, {walk}")


# Every statement is put together here, once, from names of ours: a call only binds parameters.
_EMPTY_ORG = {table: _a_page("delete", table, _KEYS[table], "org_id = $1", "org_id = $1", ", ".join(_KEYS[table])) for table in _TABLES}
_EMPTY_SOURCE = {table: _of_a_source(table) for table in _TABLES}
_COUNT = {table: f"/* pipeshub:ingest.count_{table} */ SELECT count(*) FROM ingest.{table} WHERE org_id = $1"
          for table in _TABLES}
_LOCK_ROWS = f"""/* pipeshub:ingest.lock_rows */ {_SELECT_LEDGER}
    WHERE org_id = $1 AND {_OF_SOURCE} AND id = ANY($3::text[]) ORDER BY id FOR UPDATE"""
# Every column of the details' source index is bound here, so it is as exact as the primary key. On the ledger it is not.
_DELETE_ROWS = {table: f"""/* pipeshub:ingest.delete_rows_{table} */ WITH d AS (DELETE FROM ingest.{table}
    WHERE org_id = $1 AND {of_source} AND id = ANY($3::text[]) RETURNING 1) SELECT count(*) FROM d"""
    for table, of_source in (("ingest_details", "connector_id = $2"), ("ingest_ledger", _OF_SOURCE))}
_SOURCE_USES_ALL = f"""/* pipeshub:ingest.source_uses_all */ SELECT EXISTS (SELECT 1
    FROM ingest.ingest_ledger WHERE org_id = $1 AND connector_id = $2 AND {_USES_ALL})"""
_MARK_UNRESOLVED = f"""/* pipeshub:ingest.mark_unresolved */ WITH u AS (
    UPDATE ingest.ingest_ledger SET access_state = 'unresolved', last_error = $4
    WHERE org_id = $1 AND {_OF_SOURCE} AND id = ANY($3::text[]) RETURNING 1) SELECT count(*) FROM u"""
_ORG_TOTALS = """/* pipeshub:ingest.upload_totals */ SELECT count(*) AS n, coalesce(sum(size), 0) AS bytes
    FROM ingest.ingest_uploads WHERE org_id = $1 AND state NOT IN ('kept', 'removing')"""
_SOURCE_TOTALS = """/* pipeshub:ingest.upload_totals */ SELECT count(*) AS n, coalesce(sum(size), 0) AS bytes
    FROM ingest.ingest_uploads WHERE org_id = $1 AND connector_id = $2 AND state NOT IN ('kept', 'removing')"""
# A field the patch does not name keeps its value: ``jsonb_populate_record`` starts from the row.
_MOVED = tuple(c for c in _UPLOAD_COLS if c in _UPLOAD_FIELDS or c == "state")
_MOVE_UPLOAD = f"""/* pipeshub:ingest.move_upload */ WITH m AS (UPDATE ingest.ingest_uploads u SET ({', '.join(_MOVED)}) =
    (SELECT {', '.join('x.' + c for c in _MOVED)} FROM jsonb_populate_record(u, $4::jsonb) x)
    WHERE u.org_id = $1 AND u.upload_id = $2 AND u.state = $3 AND u.connector_id = $5 RETURNING 1)
    SELECT count(*) FROM m"""
_LOCK_SESSION = f"""/* pipeshub:ingest.lock_session */ SELECT {', '.join(_SESSION_COLS)}
    FROM ingest.ingest_sessions WHERE org_id = $1 AND connector_id = $2 AND state = 'open'
    ORDER BY created_at DESC, session_id LIMIT 1 FOR UPDATE"""


# For a walk that one index gives in order. A planner that takes the source for a row or two finds "read them all by another index
# and sort" just as cheap, and then reads every row of the org to return a page.
_NO_SORT = {"enable_sort": "off"}
_SORTING = "/* pipeshub:kernel.settings */ SELECT current_setting('enable_sort')"
_SET_SORTING = "/* pipeshub:kernel.settings */ SELECT set_config('enable_sort', $1, true)"


def _scope(org_id: str, connector_id: str | None = None) -> str:
    """The org of the call: the one named, which must be the bound one. No bound org raises."""
    if not org_id or connector_id == "":
        raise ValueError("an org id and a connector id are required")
    if org_id != current_org_id():
        raise ValueError("the org named is not the bound one")
    return org_id


def _same_org(org_id: str, rows: Sequence[Any]) -> None:
    _scope(org_id)
    if any(r.org_id != org_id for r in rows):
        raise ValueError("a row of another org")


def _loaded(value: Any) -> Any:  # noqa: ANN401
    return json.loads(value) if isinstance(value, str) else value


def _ledger(r: Mapping) -> LedgerRow:
    d = dict(r)
    for c in _JSON_COLS:
        d[c] = tuple(tuple(pair) for pair in _loaded(d[c]))
    return LedgerRow(**d)


def _session(r: Mapping) -> SessionRow:
    return SessionRow(**{**dict(r), "counts": _loaded(r["counts"])})


def _source_state(doc: Mapping) -> SourceState:
    totals = doc.get("ingestTotals") or {}
    return SourceState(
        status=doc.get("status") or "",
        mode=doc.get("ingestMode") or "",
        paused=doc.get("isActive") is False,
        org_grants=bool(doc.get("orgGrantsAllowed")),
        credentials=tuple(doc.get("ingestCredentials") or ()),
        removing_lists=int(doc.get("removingLists") or 0),
        removals_left=int(doc.get("removalsLeft") or 0),
        item_limit=doc.get("ingestItemLimit"),
        round=int(doc.get("ingestRound") or 0),
        resync_required=bool(doc.get("resyncRequired")),
        restore_id=doc.get("restoreId"),
        totals={k: int(totals.get(k) or 0) for k in TOTALS},
    )


async def _delete_some(tx: Tx, org: str, connector_id: str | None, limit: int) -> int:
    """Up to ``limit`` rows of the org, or of one source of it, from the tables."""
    removed = 0
    for table in _TABLES:
        if removed >= limit:
            break
        args = (org, limit - removed) if connector_id is None else (org, limit - removed, connector_id)
        removed += await tx.fetchval((_EMPTY_ORG if connector_id is None else _EMPTY_SOURCE)[table], *args)
    return removed


async def _unsorted(tx: Tx, run: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """``run``, whose statements are walks in index order, with _NO_SORT inside a transaction that goes on with statements of
    its own: the setting is the transaction's own, and what it was before is put back. A statement that failed needs nothing
    put back: the transaction, or the savepoint it ran in, is rolled back, and the setting with it."""
    was = await tx.fetchval(_SORTING)
    await tx.execute(_SET_SORTING, _NO_SORT["enable_sort"])
    result = await run()
    await tx.execute(_SET_SORTING, was)
    return result


async def erase_org_page(tx: Tx, org: str, limit: int) -> int:
    """Part of the org erase (``delete_org_data_page``): up to ``limit`` rows of the bound org; 0 when none is left."""
    org = _scope(org)
    return await _unsorted(tx, lambda: _delete_some(tx, org, None, limit))


async def count_org_rows(tx: Tx, org: str) -> int:
    """The rows ``erase_org_page`` still has to remove."""
    total = 0
    for table in _TABLES:
        total += await tx.fetchval(_COUNT[table], _scope(org))
    return total


async def _in_tx(provider: PostgresGraphProvider, tx: str, fn: Callable[[Tx], Awaitable[Any]]) -> Any:  # noqa: ANN401
    if not tx or not provider.opens_explicit_transaction(True):
        raise ExplicitTransactionsRequired("the rows of a custom source are written only inside an explicit transaction")
    return await provider._q(fn, tx, write=True)


class IngestSourceMixin:
    """``IngestRows.touch_source``, on the provider."""

    async def touch_source(self, tx: str, org_id: str, connector_id: str, deltas: Mapping[str, int]) -> SourceState | None:
        org = _scope(org_id, connector_id)
        if unknown := set(deltas) - set(DELTAS):
            raise ValueError(f"not a counter of a source: {sorted(unknown)}")
        counters = {_COUNTERS[k]: int(v) for k, v in deltas.items() if k in _COUNTERS}
        totals = {k: int(v) for k, v in deltas.items() if k in TOTALS}

        async def go(t: Tx) -> SourceState | None:
            r = await t.fetchrow(_TOUCH, org, CollectionNames.APPS.value, connector_id, json.dumps(counters), json.dumps(totals))
            return _source_state(_loaded(r["doc"])) if r else None
        return await _in_tx(self, tx, go)


class PostgresIngestRows:
    """See ``app.services.graph_db.ingest_rows.IngestRows``."""

    def __init__(self, provider: PostgresGraphProvider) -> None:
        self._provider = provider

    async def _in(self, tx: str, fn: Callable[[Tx], Awaitable[Any]]) -> Any:  # noqa: ANN401
        return await _in_tx(self._provider, tx, fn)

    async def _own(
        self, fn: Callable[[Tx], Awaitable[Any]], *, write: bool = False, settings: Mapping[str, str] | None = None
    ) -> Any:  # noqa: ANN401
        return await self._provider._q(fn, None, write=write, settings=settings)

    # ---- the ledger --------------------------------------------------------------------------------------------------

    async def lock_rows(self, tx: str, org_id: str, connector_id: str, keys: Sequence[RowKey]) -> dict[str, LedgerRow]:
        org = _scope(org_id, connector_id)
        by_id = {k.id: k for k in keys}
        ids = sorted(by_id)

        async def claim_and_lock(t: Tx, ids: list[str]) -> dict[str, LedgerRow]:
            # both statements take the ids in one order, so two writers of the same keys never wait for each other in a ring
            await t.execute("""/* pipeshub:ingest.claim_rows */ INSERT INTO ingest.ingest_ledger (org_id, connector_id, id, entity, external_id)
                SELECT $1, $2, k.id, k.entity, k.external_id FROM unnest($3::text[], $4::text[], $5::text[]) AS k(id, entity, external_id)
                ORDER BY k.id COLLATE "C" ON CONFLICT (org_id, id) DO NOTHING""",
                            org, connector_id, ids, [by_id[i].entity for i in ids], [by_id[i].external_id for i in ids])
            rows = await t.fetch(_LOCK_ROWS, org, connector_id, ids)
            return {r["id"]: _ledger(r) for r in rows}

        async def go(t: Tx) -> dict[str, LedgerRow]:
            found: dict[str, LedgerRow] = {}
            missing = ids
            # A row deleted while we waited for its lock is skipped by the statement, and a missing key would say that
            # another source holds the id: claim it again.
            for _ in range(3):
                found |= await claim_and_lock(t, missing)
                missing = [i for i in missing if i not in found]
                if not missing:
                    break
                others = await t.fetch("""/* pipeshub:ingest.held_elsewhere */ SELECT id FROM ingest.ingest_ledger
                    WHERE org_id = $1 AND id = ANY($2::text[]) AND connector_id <> $3""", org, missing, connector_id)
                held = {r["id"] for r in others}
                missing = [i for i in missing if i not in held]
                if not missing:
                    break
            else:
                raise SerializationConflict("rows are deleted as fast as they are claimed")
            return found
        return await self._in(tx, go)

    async def read_rows(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]) -> dict[str, LedgerRow]:
        org = _scope(org_id, connector_id)
        rows = await self._in(tx, lambda t: t.fetch(_READ_ROWS, org, connector_id, list(ids)))
        return {r["id"]: _ledger(r) for r in rows}

    async def delete_rows(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]) -> int:
        org = _scope(org_id, connector_id)

        async def go(t: Tx) -> int:
            gone = 0
            for table in ("ingest_details", "ingest_ledger"):
                gone = await t.fetchval(_DELETE_ROWS[table], org, connector_id, list(ids))
            return gone
        return await self._in(tx, go)

    async def source_uses_all(self, tx: str, org_id: str, connector_id: str) -> bool:
        org = _scope(org_id, connector_id)
        return await self._in(tx, lambda t: t.fetchval(_SOURCE_USES_ALL, org, connector_id))

    async def mark_unresolved(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], reason: str) -> int:
        org = _scope(org_id, connector_id)
        return await self._in(tx, lambda t: t.fetchval(_MARK_UNRESOLVED, org, connector_id, sorted(ids), reason))

    async def save_rows(self, tx: str, org_id: str, rows: Sequence[LedgerRow]) -> None:
        _same_org(org_id, rows)
        by_id = {r.id: asdict(r) for r in rows}

        async def go(t: Tx) -> None:
            if by_id and await t.fetchval(_SAVE_ROWS, org_id, json.dumps(list(by_id.values())), list(by_id)) != len(by_id):
                raise LookupError("a row to save is not there")
        await self._in(tx, go)

    async def page(self, org_id: str, connector_id: str, entity: str, after: str | None, limit: int) -> Page[LedgerRow]:
        org = _scope(org_id, connector_id)
        # One kind, written as a range of (entity, id): only the walk index gives that order. With "entity = $3 ORDER BY id"
        # the primary key gives it too, and a planner with old statistics then reads the other sources' rows to get there.
        rows = await self._own(lambda t: t.fetch(f"""/* pipeshub:ingest.page */ {_SELECT_LEDGER}
            WHERE org_id = $1 AND connector_id = $2 AND (entity, id) > ($3, $4) AND entity <= $3 ORDER BY entity, id LIMIT $5""",
                                                 org, connector_id, entity, after or "", limit + 1), settings=_NO_SORT)
        found = tuple(_ledger(r) for r in rows[:limit])
        return Page(found, found[-1].id if len(rows) > limit else None)

    async def page_problems(self, org_id: str, connector_id: str, after: str | None, limit: int) -> Page[LedgerRow]:
        org = _scope(org_id, connector_id)
        # The condition is the partial index's, word for word, so that the planner can use it.
        rows = await self._own(lambda t: t.fetch(f"""/* pipeshub:ingest.page_problems */ {_SELECT_LEDGER}
            WHERE org_id = $1 AND connector_id = $2 AND state IN ('live', 'undefined')
              AND (problem IS NOT NULL OR access_state = 'unresolved') AND id > $3 ORDER BY id LIMIT $4""",
                                                 org, connector_id, after or "", limit + 1))
        found = tuple(_ledger(r) for r in rows[:limit])
        return Page(found, found[-1].id if len(rows) > limit else None)

    async def page_due(
        self, org_id: str, what: Due, now_ms: int, after: str | None, limit: int, connector_id: str | None = None
    ) -> Page[LedgerRow]:
        where, by = _DUE[what]
        return await self._timed(f"page_due_{what}", _SELECT_LEDGER, where, by, "id", _ledger, org_id,
                                 now_ms if what == "retry" else None, after, limit, connector_id)

    async def open_deletes(self, tx: str, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        org = _scope(org_id, connector_id)
        rows = await self._in(tx, lambda t: t.fetch(f"""/* pipeshub:ingest.open_deletes */ {_SELECT_LEDGER}
            WHERE org_id = $1 AND connector_id = $2 AND state = 'deleting' ORDER BY id LIMIT $3""", org, connector_id, limit))
        return [_ledger(r) for r in rows]

    async def old_texts(self, tx: str, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        org = _scope(org_id, connector_id)
        rows = await self._in(tx, lambda t: t.fetch(f"""/* pipeshub:ingest.old_texts */ {_SELECT_LEDGER}
            WHERE org_id = $1 AND connector_id = $2 AND old_text ORDER BY id LIMIT $3""", org, connector_id, limit))
        return [_ledger(r) for r in rows]

    async def page_expired(self, org_id: str, now_ms: int, after: str | None, limit: int) -> Page[LedgerRow]:
        return await self._timed("page_expired", _SELECT_LEDGER, "expires_at IS NOT NULL AND retry_at IS NULL", "expires_at", "id", _ledger,
                                 org_id, now_ms, after, limit)

    async def _timed(
        self, name: str, select: str, where: str, by: str, key: str, build: Callable[[Mapping], Any], org_id: str,
        until: int | None, after: str | None, limit: int, connector_id: str | None = None,
    ) -> Page[Any]:
        """One org's rows that match ``where``, by ``by`` and then ``key``; ``after`` is "<value>:<key>" of the last one.
        ``until`` bounds ``by``; ``connector_id`` keeps to one source."""
        org = _scope(org_id, connector_id)
        at, _, last = (after or "").partition(":")
        bound = "" if until is None else f" AND {by} <= $5"
        args = (org, int(at) if at else -(2**63), last, limit + 1) if until is None else (
            org, int(at) if at else -(2**63), last, limit + 1, until)
        if connector_id is not None:
            args = (*args, connector_id)
            where = f"{where} AND connector_id = ${len(args)}"
        rows = await self._own(lambda t: t.fetch(f"""/* pipeshub:ingest.{name} */ {select}
            WHERE org_id = $1 AND {where} AND ({by}, {key}) > ($2, $3){bound} ORDER BY {by}, {key} LIMIT $4""", *args))
        found = tuple(build(r) for r in rows[:limit])
        cursor = None
        if len(rows) > limit:
            value = rows[limit - 1]["expires_at" if by == "expires_at" else "retry_at" if by == "retry_at" else "updated_at"]
            cursor = f"{value or 0}:{rows[limit - 1][key]}"
        return Page(found, cursor)

    # ---- the source's app node ---------------------------------------------------------------------------------------

    async def touch_source(self, tx: str, org_id: str, connector_id: str, deltas: Mapping[str, int]) -> SourceState | None:
        _scope(org_id, connector_id)  # an empty or another org is a ValueError here, as for every method of the store
        # it writes graph.nodes, so it is the provider's method: every graph writer is (kg/registry.py)
        return await self._provider.touch_source(tx, org_id, connector_id, deltas)

    # ---- details -----------------------------------------------------------------------------------------------------

    async def read_details(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]) -> dict[str, DetailsRow]:
        org = _scope(org_id, connector_id)
        rows = await self._in(tx, lambda t: t.fetch("""/* pipeshub:ingest.read_details */ SELECT org_id, connector_id, id, attributes, facts
            FROM ingest.ingest_details WHERE org_id = $1 AND connector_id = $2 AND id = ANY($3::text[])""",
                                                 org, connector_id, list(ids)))
        return {r["id"]: DetailsRow(**{**r, "attributes": _loaded(r["attributes"]), "facts": _loaded(r["facts"])}) for r in rows}

    async def save_details(self, tx: str, org_id: str, rows: Sequence[DetailsRow]) -> None:
        _same_org(org_id, rows)
        by_id = {r.id: {"org_id": r.org_id, "connector_id": r.connector_id, "id": r.id, "attributes": r.attributes, "facts": r.facts}
                 for r in rows}

        async def go(t: Tx) -> None:
            if by_id and await t.fetchval("""/* pipeshub:ingest.save_details */ WITH u AS (INSERT INTO ingest.ingest_details AS d
                SELECT * FROM jsonb_populate_recordset(NULL::ingest.ingest_details, $1::jsonb)
                ON CONFLICT (org_id, id) DO UPDATE SET attributes = excluded.attributes, facts = excluded.facts
                    WHERE d.connector_id = excluded.connector_id RETURNING 1) SELECT count(*) FROM u""",
                                          json.dumps(list(by_id.values()))) != len(by_id):
                raise LookupError("details held by another source")
        await self._in(tx, go)

    # ---- uploads -----------------------------------------------------------------------------------------------------

    async def add_uploads(self, tx: str, org_id: str, rows: Sequence[UploadRow]) -> None:
        _same_org(org_id, rows)
        docs = json.dumps([asdict(r) for r in rows])
        await self._in(tx, lambda t: t.execute("""/* pipeshub:ingest.add_uploads */ INSERT INTO ingest.ingest_uploads
            SELECT * FROM jsonb_populate_recordset(NULL::ingest.ingest_uploads, $1::jsonb)""", docs))

    async def delete_uploads(self, tx: str, org_id: str, connector_id: str, upload_ids: Sequence[str]) -> int:
        org = _scope(org_id, connector_id)
        return await self._in(tx, lambda t: t.fetchval("""/* pipeshub:ingest.delete_uploads */ WITH d AS (DELETE FROM ingest.ingest_uploads
            WHERE org_id = $1 AND connector_id = $2 AND upload_id = ANY($3::text[]) AND state = 'removing' RETURNING 1)
            SELECT count(*) FROM d""", org, connector_id, list(upload_ids)))

    async def read_uploads(
        self, tx: str, org_id: str, connector_id: str, upload_ids: Sequence[str]
    ) -> dict[str, UploadRow]:
        org = _scope(org_id, connector_id)
        rows = await self._in(tx, lambda t: t.fetch(f"""/* pipeshub:ingest.read_uploads */ {_SELECT_UPLOADS}
            WHERE org_id = $1 AND connector_id = $2 AND upload_id = ANY($3::text[])""",
                                                 org, connector_id, list(upload_ids)))
        return {r["upload_id"]: UploadRow(**dict(r)) for r in rows}

    async def source_uploads(
        self, tx: str, org_id: str, connector_id: str, after: str | None, limit: int
    ) -> list[UploadRow]:
        org = _scope(org_id, connector_id)
        rows = await self._in(tx, lambda t: t.fetch(f"""/* pipeshub:ingest.source_uploads */ {_SELECT_UPLOADS}
            WHERE org_id = $1 AND connector_id = $2 AND upload_id > $3 ORDER BY upload_id LIMIT $4""",
                                                 org, connector_id, after or "", limit))
        return [UploadRow(**dict(r)) for r in rows]

    async def upload_totals(self, org_id: str, connector_id: str | None) -> tuple[int, int]:
        org = _scope(org_id, connector_id)
        r = await self._own(lambda t: t.fetchrow(_ORG_TOTALS, org) if connector_id is None
                            else t.fetchrow(_SOURCE_TOTALS, org, connector_id))
        return int(r["n"]), int(r["bytes"])

    async def page_unfinished_uploads(self, org_id: str, updated_before_ms: int, limit: int) -> list[UploadRow]:
        org = _scope(org_id)
        rows = await self._own(lambda t: t.fetch(f"""/* pipeshub:ingest.page_unfinished_uploads */ {_SELECT_UPLOADS}
            WHERE org_id = $1 AND state <> 'kept' AND updated_at < $2 ORDER BY updated_at, upload_id LIMIT $3""",
                                                 org, updated_before_ms, limit))
        return [UploadRow(**dict(r)) for r in rows]

    async def move_upload(
        self, tx: str, org_id: str, connector_id: str, upload_id: str, expect: UploadState, to: UploadState, /,
        **changes: object,
    ) -> bool:
        org = _scope(org_id, connector_id)
        if unknown := set(changes) - _UPLOAD_FIELDS:
            raise ValueError(f"not a field a move may set: {sorted(unknown)}")
        patch = json.dumps({**changes, "state": to})
        return bool(await self._in(tx, lambda t: t.fetchval(_MOVE_UPLOAD, org, upload_id, expect, patch, connector_id)))

    # ---- sessions ----------------------------------------------------------------------------------------------------

    async def list_sessions(self, tx: str, org_id: str, connector_id: str) -> list[SessionRow]:
        org = _scope(org_id, connector_id)
        found = await self._in(tx, lambda t: t.fetch(f"""/* pipeshub:ingest.list_sessions */ SELECT {', '.join(_SESSION_COLS)}
            FROM ingest.ingest_sessions WHERE org_id = $1 AND connector_id = $2 ORDER BY round, session_id""",
                                                     org, connector_id))
        return [_session(r) for r in found]

    async def lock_session(self, tx: str, org_id: str, connector_id: str) -> SessionRow | None:
        org = _scope(org_id, connector_id)
        r = await self._in(tx, lambda t: t.fetchrow(_LOCK_SESSION, org, connector_id))
        return _session(r) if r else None

    async def page_expired_sessions(self, org_id: str, now_ms: int, after: str | None, limit: int) -> Page[SessionRow]:
        return await self._timed("page_expired_sessions", f"SELECT {', '.join(_SESSION_COLS)} FROM ingest.ingest_sessions",
                                 "expires_at IS NOT NULL", "expires_at", "session_id", _session, org_id, now_ms, after, limit)

    async def delete_sessions(self, tx: str, org_id: str, session_ids: Sequence[str], now_ms: int) -> int:
        org = _scope(org_id)
        return await self._in(tx, lambda t: t.fetchval("""/* pipeshub:ingest.delete_sessions */ WITH d AS (DELETE FROM ingest.ingest_sessions
            WHERE org_id = $1 AND session_id = ANY($2::text[]) AND state <> 'open' AND expires_at <= $3 RETURNING 1)
            SELECT count(*) FROM d""", org, list(session_ids), now_ms))

    async def save_session(self, tx: str, org_id: str, row: SessionRow) -> None:
        _same_org(org_id, [row])
        doc = json.dumps([{c: dict(row.counts) if c == "counts" else getattr(row, c) for c in _SESSION_COLS}])
        await self._in(tx, lambda t: t.execute("""/* pipeshub:ingest.save_session */ INSERT INTO ingest.ingest_sessions
            SELECT * FROM jsonb_populate_recordset(NULL::ingest.ingest_sessions, $1::jsonb)
            ON CONFLICT (org_id, connector_id, session_id) DO UPDATE SET sync_id = excluded.sync_id, state = excluded.state,
                round = excluded.round, created_at = excluded.created_at, counts = excluded.counts, hold_id = excluded.hold_id,
                expires_at = excluded.expires_at""", doc))

    # ---- what is under what ------------------------------------------------------------------------------------------

    @staticmethod
    async def _child_ids(t: Tx, org: str, connector_id: str, ids: Sequence[str], after: str, limit: int | None) -> list[str]:
        # each arm walks its index in id order; sorting instead means reading every child there is to answer a page
        rows = await _unsorted(t, lambda: t.fetch(_CHILD_IDS, org, connector_id, list(ids), after, limit))
        return [r["id"] for r in rows]

    async def children(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], after: str | None, limit: int
    ) -> Page[LedgerRow]:
        org = _scope(org_id, connector_id)

        async def go(t: Tx) -> list:
            found = await self._child_ids(t, org, connector_id, ids, after or "", limit + 1)
            return await t.fetch(f"""/* pipeshub:ingest.children */ {_SELECT_LEDGER}
                WHERE org_id = $1 AND id = ANY($2::text[]) ORDER BY id""", org, found)
        rows = await self._in(tx, go)
        found = tuple(_ledger(r) for r in rows[:limit])
        return Page(found, found[-1].id if len(rows) > limit else None)

    async def count_below(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], cap: int) -> int:
        org = _scope(org_id, connector_id)

        async def go(t: Tx) -> int:
            seen = set(ids)
            level, count = list(seen), 0
            while level and count < cap:
                # at most len(seen) of the answer were met before, so this many holds every new row the cap can take
                found = await self._child_ids(t, org, connector_id, level, "", cap + len(seen))
                level = [i for i in found if i not in seen]
                seen.update(level)
                count += len(level)
            return min(count, cap)
        return await self._in(tx, go)

    async def depth_below(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], cap: int) -> int:
        org = _scope(org_id, connector_id)

        async def go(t: Tx) -> int:
            seen = set(ids)
            level, depth = list(seen), 0
            while level and depth < cap:
                level = [i for i in await self._child_ids(t, org, connector_id, level, "", None) if i not in seen]
                seen.update(level)
                depth += bool(level)
            return depth
        return await self._in(tx, go)

    async def ancestors(self, tx: str, org_id: str, connector_id: str, id: str, cap: int) -> list[LedgerRow]:  # noqa: A002
        org = _scope(org_id, connector_id)

        async def go(t: Tx) -> list[LedgerRow]:
            async def one(where: str, *args: object) -> LedgerRow | None:
                # the smallest id of the few that match, picked here: "ORDER BY id LIMIT 1" reads the primary key in id order instead
                rows = await t.fetch(f"""/* pipeshub:ingest.ancestor */ {_SELECT_LEDGER}
                    WHERE org_id = $1 AND connector_id = $2 AND {where}""", org, connector_id, *args)
                return _ledger(min(rows, key=lambda r: r["id"])) if rows else None

            first = await t.fetchrow(_ANCESTOR_START, org, connector_id, [id])
            row = _ledger(first) if first else None
            above: list[LedgerRow] = []
            while row and len(above) < cap:
                pending = row.pending_container is not None or row.pending_parent is not None
                parent = row.pending_parent if pending else row.parent
                row = await one("entity = $3 AND external_id = $4", row.entity, parent) if parent is not None else None
                if row:
                    above.append(row)
            return above
        return await self._in(tx, go)

    # ---- removing a source -------------------------------------------------------------------------------------------

    async def delete_source_page(self, org_id: str, connector_id: str, limit: int) -> int:
        org = _scope(org_id, connector_id)
        return await self._own(lambda t: _delete_some(t, org, connector_id, limit), write=True, settings=_NO_SORT)
