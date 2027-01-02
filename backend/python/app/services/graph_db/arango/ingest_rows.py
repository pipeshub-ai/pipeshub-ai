"""``IngestRows`` on ArangoDB (``services/graph_db/ingest_rows.py`` says what each method does).

What ArangoDB gives, and what this rests on (``tests/integration/graph_db/test_ingest_rows_arango.py`` pins it):

- A stream transaction reads one snapshot. Writing a key another transaction holds, or one changed since the snapshot,
  fails at once with errorNum 1200; nothing waits. The caller runs the whole transaction again.
- Only writes are checked. So a row is claimed by replacing it (a new revision even when nothing differs) and the
  source is locked by raising a counter on it: whatever was only read may have changed by the commit. A read is as old as
  the transaction, also after ``touch_source``, so what is judged by a read holds only if its every writer touches too.
- Tested on a single server. ArangoDB documents that a sharded cluster takes its snapshot per DB-Server and does not
  commit atomically across servers, so neither holds there. A OneShard database keeps everything on one DB-Server.

A document's key is the row's own id (``INGEST_COLLECTIONS``), so every statement filters ``orgId``. The ledger holds
derived fields, each set only while it says something, so their sparse indexes hold no other row: ``due*`` while a row
is unfinished, ``under*`` (its place, the pending one first) while it is ``live`` or ``deleting``, ``usesAll``.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import random
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.custom_source.model import LedgerRow, SourceState
from app.services.graph_db.arango.arango_http_client import ARANGO_CONFLICT
from app.services.graph_db.ingest_rows import (
    DELTAS,
    INGEST_COLLECTIONS,
    TOTALS,
    DetailsRow,
    ExplicitTransactionsRequired,
    Page,
    SessionRow,
    UploadRow,
)
from app.utils.db_query_log import expecting

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.ingest_rows import Due, RowKey, UploadState

LEDGER = CollectionNames.INGEST_LEDGER.value
DETAILS = CollectionNames.INGEST_DETAILS.value
SESSIONS = CollectionNames.INGEST_SESSIONS.value
UPLOADS = CollectionNames.INGEST_UPLOADS.value
APPS = CollectionNames.APPS.value

# ``touch_source`` also writes ``apps``.
COLLECTIONS = INGEST_COLLECTIONS

_DUE_FIELDS = {"deleting": "dueDeleting", "list_job": "dueListJob", "move": "dueMove", "retry": "dueRetry"}

# collection, fields, sparse, name
INDEXES: tuple[tuple[str, tuple[str, ...], bool, str], ...] = (
    (LEDGER, ("orgId", "connectorId", "entity", "id"), False, "ingest_ledger_key"),
    (LEDGER, ("orgId", "connectorId", "entity", "externalId"), False, "ingest_ledger_external"),
    (LEDGER, ("orgId", "connectorId", "hasProblem", "id"), True, "ingest_ledger_problem"),
    (LEDGER, ("orgId", "connectorId", "hasOldText"), True, "ingest_ledger_old_text"),
    *((LEDGER, ("orgId", field), True, f"ingest_ledger_{field}") for field in _DUE_FIELDS.values()),
    *((LEDGER, ("orgId", "connectorId", field), True, f"ingest_ledger_source_{field}") for field in _DUE_FIELDS.values()),
    (LEDGER, ("orgId", "expiresKey"), True, "ingest_ledger_expires_key"),
    (LEDGER, ("orgId", "connectorId", "entity", "underContainer", "id"), True, "ingest_ledger_in_container"),
    (LEDGER, ("orgId", "connectorId", "entity", "underParent", "id"), True, "ingest_ledger_under_parent"),
    (LEDGER, ("orgId", "connectorId", "usesAll"), True, "ingest_ledger_uses_all"),
    (DETAILS, ("orgId", "connectorId"), False, "ingest_details_source"),
    (SESSIONS, ("orgId", "connectorId", "state"), False, "ingest_sessions_source"),
    (SESSIONS, ("orgId", "expiresAt"), True, "ingest_sessions_expires"),
    (UPLOADS, ("orgId", "connectorId"), False, "ingest_uploads_source"),
    (UPLOADS, ("orgId", "connectorId", "uploadId"), False, "ingest_uploads_source_id"),
    (UPLOADS, ("orgId", "dueAt"), True, "ingest_uploads_due"),
    (UPLOADS, ("orgId", "countedBytes"), True, "ingest_uploads_counted"),
    (UPLOADS, ("orgId", "connectorId", "countedBytes"), True, "ingest_uploads_source_counted"),
)

_DELETE_ATTEMPTS = 6
_ALL_ROWS = 2**31
_REPLACE_ITSELF = 'UNSET(OLD, "_id", "_key", "_rev")'


def _using(index: str) -> str:
    """Forced: left to choose, the optimizer takes any index that starts with ``orgId`` and reads every row of the org.
    A sparse index serves only a statement that bounds every one of its fields, so they index no tie-breaker."""
    return f'OPTIONS {{ indexHint: "{index}", forceIndexHint: true }}'


def _by_id(collection: str) -> str:
    """The documents of ``@ids``, by key: filtered on ``_key`` the optimizer may read the whole org instead."""
    return f'FOR d IN DOCUMENT("{collection}", @ids)'


def _once(ids: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(ids))      # a document removed twice is an error


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    return value


def _to_doc(row: object, id_: str) -> dict[str, Any]:
    doc = {_camel(f.name): _plain(getattr(row, f.name)) for f in dataclasses.fields(row)}
    doc["_key"] = id_
    return doc


def _place(row: LedgerRow) -> tuple[str | None, str | None]:
    """The container and parent the row is in: the pending pair while a move is under way."""
    if row.pending_container is not None or row.pending_parent is not None:
        return row.pending_container, row.pending_parent
    return row.container, row.parent


def _moment(at: int, row_id: str) -> str:
    """Time and then id as one string that sorts as they do: a listing by time is then one range of one index, so
    rows of the same moment are not all read for every page."""
    return f"{at:019d}:{row_id}"


def _ledger_doc(row: LedgerRow) -> dict[str, Any]:
    doc = _to_doc(row, row.id)
    since = row.updated_at or 0
    due = {
        "deleting": since if row.state == "deleting" else None,
        "list_job": since if row.list_job is not None else None,
        "move": since if row.pending_container is not None or row.pending_parent is not None else None,
        "retry": row.retry_at,
    }
    doc.update({_DUE_FIELDS[what]: _moment(at, row.id) for what, at in due.items() if at is not None})
    # A row that still owes an event is not listed as expired.
    if row.expires_at is not None and row.retry_at is None:
        doc["expiresKey"] = _moment(row.expires_at, row.id)
    if row.state in ("live", "deleting"):
        container, parent = _place(row)
        if container is not None and row.entity == "item":
            doc["underContainer"] = container
        if parent is not None:
            doc["underParent"] = parent
    if row.state in ("live", "undefined") and (row.problem is not None or row.access_state == "unresolved"):
        doc["hasProblem"] = True
    if row.old_text:
        doc["hasOldText"] = True
    if row.state not in ("deleted", "swept") and "all" in (row.combine, row.pending_combine):
        doc["usesAll"] = True
    return doc


def _from_doc(cls: type, doc: Mapping) -> Any:  # noqa: ANN401
    return cls(**{f.name: doc[_camel(f.name)] for f in dataclasses.fields(cls) if _camel(f.name) in doc})


def _ledger_row(doc: Mapping) -> LedgerRow:
    pairs = {k: tuple(tuple(p) for p in doc.get(k) or ()) for k in ("accessClients", "contentClients")}
    return _from_doc(LedgerRow, {**doc, **pairs})


class ArangoIngestRows:
    def __init__(self, provider: ArangoHTTPProvider) -> None:
        self.provider = provider

    async def ensure_schema(self) -> None:
        client = self.provider.http_client
        for name in COLLECTIONS:
            if not await client.create_collection(name):
                raise RuntimeError(f"the collection {name} could not be created")
        for collection, fields, sparse, name in INDEXES:
            if not await client.ensure_persistent_index(collection, list(fields), sparse=sparse, name=name):
                raise RuntimeError(f"the index {name} could not be created")

    def _check(self, org_id: str, connector_id: str | None = None) -> None:
        if not org_id or connector_id == "":
            raise ValueError("org_id and connector_id must not be empty")
        if not self.provider.opens_explicit_transaction(True):
            raise ExplicitTransactionsRequired("the rows of a custom source need explicit transactions")

    def _check_tx(self, tx: str, org_id: str, connector_id: str | None = None) -> None:
        self._check(org_id, connector_id)
        if not tx:
            raise ExplicitTransactionsRequired("no transaction: each statement would commit on its own")

    async def _aql(self, query: str, bind: dict[str, Any], tx: str | None = None) -> list[Any]:
        with expecting(ARANGO_CONFLICT):      # losing to another writer is an answer here: the caller runs again
            return await self.provider.http_client.execute_aql(query, bind, txn_id=tx)

    # --- the ledger ----------------------------------------------------------------------------------------------

    async def lock_rows(self, tx: str, org_id: str, connector_id: str, keys: Sequence[RowKey]) -> dict[str, LedgerRow]:
        self._check_tx(tx, org_id, connector_id)
        claims = {k.id: _ledger_doc(LedgerRow(org_id, connector_id, k.id, k.entity, k.external_id)) for k in keys}
        docs = await self._aql(
            f"""FOR r IN @rows
                UPSERT {{ _key: r._key }} INSERT r REPLACE {_REPLACE_ITSELF} IN {CollectionNames.INGEST_LEDGER.value}
                RETURN NEW.orgId == @org AND NEW.connectorId == @connector ? NEW : null""",
            {"rows": [claims[i] for i in sorted(claims)], "org": org_id, "connector": connector_id}, tx,
        )
        return {d["id"]: _ledger_row(d) for d in docs if d}

    async def read_rows(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]
    ) -> dict[str, LedgerRow]:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._aql(
            f"{_by_id(LEDGER)} FILTER d.orgId == @org AND d.connectorId == @connector RETURN d",
            {"ids": _once(ids), "org": org_id, "connector": connector_id}, tx,
        )
        return {d["id"]: _ledger_row(d) for d in docs}

    async def delete_rows(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]) -> int:
        self._check_tx(tx, org_id, connector_id)
        bind = {"ids": _once(ids), "org": org_id, "connector": connector_id}
        removed = [
            await self._aql(
                f"""{_by_id(collection)} FILTER d.orgId == @org AND d.connectorId == @connector
                    REMOVE d IN {collection} RETURN 1""",
                bind, tx,
            )
            for collection in (LEDGER, DETAILS)
        ]
        return len(removed[0])

    async def source_uses_all(self, tx: str, org_id: str, connector_id: str) -> bool:
        self._check_tx(tx, org_id, connector_id)
        return bool(await self._aql(
            f"""FOR d IN {LEDGER} {_using("ingest_ledger_uses_all")}
                FILTER d.orgId == @org AND d.connectorId == @connector AND d.usesAll == true
                LIMIT 1 RETURN 1""",
            {"org": org_id, "connector": connector_id}, tx,
        ))

    async def save_rows(self, tx: str, org_id: str, rows: Sequence[LedgerRow]) -> None:
        self._check_tx(tx, org_id)
        if any(r.org_id != org_id for r in rows):
            raise ValueError("a row of another org")
        docs = {r.id: _ledger_doc(r) for r in rows}
        # A round never goes back, whatever the row saved was read from: a full sync takes a lower one as not sent.
        saved = await self._aql(
            f"""FOR r IN @rows
                FOR d IN {LEDGER} FILTER d._key == r._key AND d.orgId == @org AND d.connectorId == r.connectorId
                    REPLACE d WITH MERGE(r, {{ round: MAX([d.round || 0, r.round || 0]) }}) IN {CollectionNames.INGEST_LEDGER.value} RETURN 1""",
            {"rows": list(docs.values()), "org": org_id}, tx,
        )
        if len(saved) != len(docs):
            raise LookupError("a row to save is not there")

    async def mark_unresolved(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], reason: str) -> int:
        self._check_tx(tx, org_id, connector_id)
        return len(await self._aql(
            f"""{_by_id(LEDGER)} FILTER d.orgId == @org AND d.connectorId == @connector
                UPDATE d WITH {{accessState: "unresolved", lastError: @reason,
                    hasProblem: d.state IN ["live", "undefined"] ? true : null}}
                IN {CollectionNames.INGEST_LEDGER.value} OPTIONS {{ keepNull: false }}
                RETURN 1""",
            {"ids": _once(ids), "org": org_id, "connector": connector_id, "reason": reason}, tx,
        ))

    async def touch_source(
        self, tx: str, org_id: str, connector_id: str, deltas: Mapping[str, int]
    ) -> SourceState | None:
        self._check_tx(tx, org_id, connector_id)
        if unknown := set(deltas) - set(DELTAS):
            raise ValueError(f"not a counter of a source: {sorted(unknown)}")
        docs = await self._aql(
            f"""FOR d IN {APPS} FILTER d._key == @key AND d.orgId == @org
                LET totals = ZIP(ATTRIBUTES(@totals), (FOR k IN ATTRIBUTES(@totals) RETURN NOT_NULL(d.ingestTotals[k], 0) + @totals[k]))
                UPDATE d WITH {{
                    ingestSeq: NOT_NULL(d.ingestSeq, 0) + 1,
                    ingestTotals: MERGE(NOT_NULL(d.ingestTotals, {{}}), totals),
                    removingLists: NOT_NULL(d.removingLists, 0) + @removing,
                    removalsLeft: NOT_NULL(d.removalsLeft, 0) + @left,
                    ingestRound: NOT_NULL(d.ingestRound, 0) + @round
                }} IN {APPS}
                RETURN NEW""",
            {
                "key": connector_id, "org": org_id,
                "totals": {k: v for k, v in deltas.items() if k in TOTALS},
                "removing": deltas.get("removing_lists", 0), "left": deltas.get("removals_left", 0),
                "round": deltas.get("round", 0),
            },
            tx,
        )
        if not docs:
            return None
        app = docs[0]
        return SourceState(
            status=app.get("status") or "",
            mode=app.get("ingestMode") or "",
            paused=app.get("isActive") is False,
            org_grants=bool(app.get("orgGrantsAllowed")),
            credentials=tuple(app.get("ingestCredentials") or ()),
            removing_lists=app["removingLists"],
            removals_left=app["removalsLeft"],
            resync_required=bool(app.get("resyncRequired")),
            restore_id=app.get("restoreId"),
            totals=app["ingestTotals"],
            item_limit=app.get("ingestItemLimit"),
            round=app["ingestRound"],
        )

    async def read_details(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]
    ) -> dict[str, DetailsRow]:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._aql(
            f"{_by_id(DETAILS)} FILTER d.orgId == @org AND d.connectorId == @connector RETURN d",
            {"ids": _once(ids), "org": org_id, "connector": connector_id}, tx,
        )
        return {d["id"]: _from_doc(DetailsRow, d) for d in docs}

    async def _put(self, tx: str, collection: str, docs: list[dict[str, Any]]) -> None:
        """Insert or replace; a document another source holds under the same key stays and is an error."""
        mine = await self._aql(
            f"""FOR r IN @rows
                UPSERT {{ _key: r._key }} INSERT r
                REPLACE (OLD.orgId == r.orgId AND OLD.connectorId == r.connectorId ? r : {_REPLACE_ITSELF})
                IN {collection}
                RETURN NEW.orgId == r.orgId AND NEW.connectorId == r.connectorId""",
            {"rows": docs}, tx,
        )
        if not all(mine):
            raise LookupError("the id belongs to another source")

    async def save_details(self, tx: str, org_id: str, rows: Sequence[DetailsRow]) -> None:
        self._check_tx(tx, org_id)
        if any(r.org_id != org_id for r in rows):
            raise ValueError("a row of another org")
        await self._put(tx, DETAILS, [_to_doc(r, r.id) for r in rows])

    async def page(
        self, org_id: str, connector_id: str, entity: str, after: str | None, limit: int
    ) -> Page[LedgerRow]:
        self._check(org_id, connector_id)
        docs = await self._aql(
            f"""FOR d IN {LEDGER} {_using("ingest_ledger_key")}
                FILTER d.orgId == @org AND d.connectorId == @connector AND d.entity == @entity AND d.id > @after
                SORT d.id LIMIT @limit RETURN d""",
            {"org": org_id, "connector": connector_id, "entity": entity, "after": after or "", "limit": limit + 1},
        )
        rows = tuple(_ledger_row(d) for d in docs[:limit])
        return Page(rows, rows[-1].id if len(docs) > limit else None)

    async def page_problems(self, org_id: str, connector_id: str, after: str | None, limit: int) -> Page[LedgerRow]:
        self._check(org_id, connector_id)
        docs = await self._aql(
            f"""FOR d IN {LEDGER} {_using("ingest_ledger_problem")}
                FILTER d.orgId == @org AND d.connectorId == @connector AND d.hasProblem == true AND d.id > @after
                SORT d.id LIMIT @limit RETURN d""",
            {"org": org_id, "connector": connector_id, "after": after or "", "limit": limit + 1},
        )
        rows = tuple(_ledger_row(d) for d in docs[:limit])
        return Page(rows, rows[-1].id if len(docs) > limit else None)

    async def page_due(
        self, org_id: str, what: Due, now_ms: int, after: str | None, limit: int, connector_id: str | None = None
    ) -> Page[LedgerRow]:
        self._check(org_id, connector_id)
        field = _DUE_FIELDS[what]
        source, index, bind = "", f"ingest_ledger_{field}", {}
        if connector_id is not None:
            source, index = "AND d.connectorId == @connector", f"ingest_ledger_source_{field}"
            bind["connector"] = connector_id
        return await self._by_moment(
            field, index, source, org_id, after, limit, now_ms if what == "retry" else None, bind)

    async def _by_moment(
        self, field: str, index: str, source: str, org_id: str, after: str | None, limit: int, until_ms: int | None,
        bind: dict[str, Any],
    ) -> Page[LedgerRow]:
        """The org's rows that have ``field`` (a ``_moment``), oldest first; ``after`` is the last one's value."""
        bind |= {"org": org_id, "after": after or "", "limit": limit + 1}
        until = ""
        if until_ms is not None:
            until, bind["until"] = f"AND d.{field} < @until", _moment(until_ms + 1, "")
        docs = await self._aql(
            f"""FOR d IN {LEDGER} {_using(index)} FILTER d.orgId == @org {source} AND d.{field} > @after {until}
                SORT d.{field} LIMIT @limit RETURN d""",
            bind,
        )
        more = len(docs) > limit
        return Page(tuple(_ledger_row(d) for d in docs[:limit]), docs[limit - 1][field] if more else None)

    async def open_deletes(self, tx: str, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._aql(
            f"""FOR d IN {LEDGER} {_using("ingest_ledger_source_dueDeleting")}
                FILTER d.orgId == @org AND d.connectorId == @connector AND d.dueDeleting > ""
                LIMIT @limit RETURN d""",
            {"org": org_id, "connector": connector_id, "limit": limit}, tx,
        )
        return [_ledger_row(d) for d in docs]

    async def old_texts(self, tx: str, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._aql(
            f"""FOR d IN {LEDGER} {_using("ingest_ledger_old_text")}
                FILTER d.orgId == @org AND d.connectorId == @connector AND d.hasOldText == true
                LIMIT @limit RETURN d""",
            {"org": org_id, "connector": connector_id, "limit": limit}, tx,
        )
        return [_ledger_row(d) for d in docs]

    async def page_expired(self, org_id: str, now_ms: int, after: str | None, limit: int) -> Page[LedgerRow]:
        self._check(org_id)
        return await self._by_moment("expiresKey", "ingest_ledger_expires_key", "", org_id, after, limit, now_ms, {})

    async def add_uploads(self, tx: str, org_id: str, rows: Sequence[UploadRow]) -> None:
        self._check_tx(tx, org_id)
        if any(r.org_id != org_id for r in rows):
            raise ValueError("a row of another org")
        docs = [_to_doc(r, r.upload_id) for r in rows]
        for doc, row in zip(docs, rows, strict=True):
            if row.state != "kept":
                doc["dueAt"] = row.updated_at
            if row.state not in ("kept", "removing"):
                doc["countedBytes"] = row.size or 0
        await self._aql(f"FOR r IN @rows INSERT r INTO {UPLOADS}", {"rows": docs}, tx)

    async def read_uploads(
        self, tx: str, org_id: str, connector_id: str, upload_ids: Sequence[str]
    ) -> dict[str, UploadRow]:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._aql(
            f"{_by_id(UPLOADS)} FILTER d.orgId == @org AND d.connectorId == @connector RETURN d",
            {"ids": _once(upload_ids), "org": org_id, "connector": connector_id}, tx,
        )
        return {d["uploadId"]: _from_doc(UploadRow, d) for d in docs}

    async def source_uploads(
        self, tx: str, org_id: str, connector_id: str, after: str | None, limit: int
    ) -> list[UploadRow]:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._aql(
            f"""FOR d IN {UPLOADS} {_using("ingest_uploads_source_id")}
                FILTER d.orgId == @org AND d.connectorId == @connector AND d.uploadId > @after
                SORT d.uploadId LIMIT @limit RETURN d""",
            {"org": org_id, "connector": connector_id, "after": after or "", "limit": limit}, tx,
        )
        return [_from_doc(UploadRow, d) for d in docs]

    async def delete_uploads(self, tx: str, org_id: str, connector_id: str, upload_ids: Sequence[str]) -> int:
        self._check_tx(tx, org_id, connector_id)
        return len(await self._aql(
            f"""{_by_id(UPLOADS)} FILTER d.orgId == @org AND d.connectorId == @connector AND d.state == "removing"
                REMOVE d IN {UPLOADS} RETURN 1""",
            {"ids": _once(upload_ids), "org": org_id, "connector": connector_id}, tx,
        ))

    async def page_unfinished_uploads(self, org_id: str, updated_before_ms: int, limit: int) -> list[UploadRow]:
        self._check(org_id)
        docs = await self._aql(
            f"""FOR d IN {UPLOADS} {_using("ingest_uploads_due")} FILTER d.orgId == @org AND d.dueAt >= 0 AND d.dueAt < @before
                SORT d.dueAt, d.uploadId LIMIT @limit RETURN d""",
            {"org": org_id, "before": updated_before_ms, "limit": limit},
        )
        return [_from_doc(UploadRow, d) for d in docs]

    async def upload_totals(self, org_id: str, connector_id: str | None) -> tuple[int, int]:
        """Uploads neither ``kept`` nor ``removing``, and their declared bytes; the index alone answers."""
        self._check(org_id, connector_id)
        bind = {"org": org_id}
        source, index = "", "ingest_uploads_counted"      # a sparse index serves no range behind a range
        if connector_id is not None:
            source, index = "AND d.connectorId == @connector", "ingest_uploads_source_counted"
            bind["connector"] = connector_id
        docs = await self._aql(
            f"""FOR d IN {UPLOADS} {_using(index)}
                FILTER d.orgId == @org {source} AND d.countedBytes >= 0
                COLLECT AGGREGATE count = COUNT(1), bytes = SUM(d.countedBytes)
                RETURN [count, bytes]""",
            bind,
        )
        count, size = docs[0]
        return count, size or 0

    async def move_upload(
        self, tx: str, org_id: str, connector_id: str, upload_id: str, expect: UploadState, to: UploadState, /,
        **fields: object,
    ) -> bool:
        self._check_tx(tx, org_id, connector_id)
        settable = {f.name for f in dataclasses.fields(UploadRow)} - {
            "org_id", "connector_id", "upload_id", "owner_id", "state",
        }
        if unknown := set(fields) - settable:
            raise ValueError(f"not a field a move may set: {sorted(unknown)}")
        patch = {_camel(k): v for k, v in fields.items()}
        # keepNull false: a null removes the attribute, which takes the upload out of that sparse index.
        moved = await self._aql(
            f"""FOR d IN {UPLOADS} FILTER d._key == @key AND d.orgId == @org AND d.connectorId == @connector
                    AND d.state == @expect
                UPDATE d WITH MERGE(@patch, {{
                    state: @to, dueAt: @to == "kept" ? null : NOT_NULL(@patch.updatedAt, d.updatedAt),
                    countedBytes: @to IN ["kept", "removing"] ? null : NOT_NULL(@patch.size, d.size, 0)
                }})
                IN {UPLOADS} OPTIONS {{ keepNull: false }}
                RETURN 1""",
            {"key": upload_id, "org": org_id, "connector": connector_id, "expect": expect, "to": to, "patch": patch}, tx,
        )
        return bool(moved)

    async def list_sessions(self, tx: str, org_id: str, connector_id: str) -> list[SessionRow]:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._aql(
            f"FOR d IN {SESSIONS} FILTER d.orgId == @org AND d.connectorId == @connector SORT d.round, d._key RETURN d",
            {"org": org_id, "connector": connector_id}, tx,
        )
        return [_from_doc(SessionRow, d) for d in docs]

    async def lock_session(self, tx: str, org_id: str, connector_id: str) -> SessionRow | None:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._aql(
            f"""FOR d IN {SESSIONS} FILTER d.orgId == @org AND d.connectorId == @connector AND d.state == "open"
                SORT d._key LIMIT 1
                REPLACE d WITH UNSET(d, "_id", "_key", "_rev") IN {CollectionNames.INGEST_SESSIONS.value}
                RETURN NEW""",
            {"org": org_id, "connector": connector_id}, tx,
        )
        return _from_doc(SessionRow, docs[0]) if docs else None

    async def save_session(self, tx: str, org_id: str, row: SessionRow) -> None:
        self._check_tx(tx, org_id, row.connector_id)
        if row.org_id != org_id:
            raise ValueError("a row of another org")
        await self._put(tx, SESSIONS, [_to_doc(row, row.session_id)])

    async def page_expired_sessions(
        self, org_id: str, now_ms: int, after: str | None, limit: int
    ) -> Page[SessionRow]:
        self._check(org_id)
        at, _, last = (after or "0:").partition(":")
        docs = await self._aql(
            f"""FOR d IN {SESSIONS} {_using("ingest_sessions_expires")}
                FILTER d.orgId == @org AND d.expiresAt >= @at AND d.expiresAt <= @now
                FILTER d.expiresAt > @at OR d.sessionId > @last
                SORT d.expiresAt, d.sessionId LIMIT @limit RETURN d""",
            {"org": org_id, "at": int(at), "last": last, "now": now_ms, "limit": limit + 1},
        )
        rows = tuple(_from_doc(SessionRow, d) for d in docs[:limit])
        return Page(rows, f"{rows[-1].expires_at}:{rows[-1].session_id}" if len(docs) > limit else None)

    async def delete_sessions(self, tx: str, org_id: str, session_ids: Sequence[str], now_ms: int) -> int:
        self._check_tx(tx, org_id)
        return len(await self._aql(
            f"""{_by_id(SESSIONS)} FILTER d.orgId == @org AND d.state != "open"
                    AND d.expiresAt != null AND d.expiresAt <= @now
                REMOVE d IN {SESSIONS} RETURN 1""",
            {"ids": _once(session_ids), "org": org_id, "now": now_ms}, tx,
        ))

    # --- what is under what --------------------------------------------------------------------------------------

    async def _below(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], after: str, exclude: Sequence[str], limit: int
    ) -> list[dict[str, Any]]:
        """The rows directly under ``ids`` (see ``children``), past ``after`` and not in ``exclude``. One index range
        per parent and kind of child, each cut at ``limit``, so the rest of the source is not read."""
        def under(entity: str, field: str, index: str) -> str:
            return f"""(FOR d IN {LEDGER} {_using(index)}
                    FILTER d.orgId == @org AND d.connectorId == @connector AND d.entity == "{entity}"
                        AND d.{field} == p.externalId AND d.{field} != null AND d.id > @after
                    FILTER d.id NOT IN @exclude
                    SORT d.id LIMIT @limit RETURN d)"""

        return await self._aql(
            f"""FOR k IN @ids
                    LET p = DOCUMENT("{LEDGER}", k)
                    FILTER p != null AND p.orgId == @org AND p.connectorId == @connector
                        AND p.entity IN ["item", "container"]
                    FOR d IN APPEND(
                            p.entity == "container" ? {under("item", "underContainer", "ingest_ledger_in_container")}
                                                    : {under("item", "underParent", "ingest_ledger_under_parent")},
                            p.entity == "container" ? {under("container", "underParent", "ingest_ledger_under_parent")} : [])
                        COLLECT id = d.id INTO same = d
                        SORT id LIMIT @limit
                        RETURN same[0]""",
            {
                "ids": list(ids), "org": org_id, "connector": connector_id, "after": after,
                "exclude": list(exclude), "limit": limit,
            },
            tx,
        )

    async def children(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], after: str | None, limit: int
    ) -> Page[LedgerRow]:
        self._check_tx(tx, org_id, connector_id)
        docs = await self._below(tx, org_id, connector_id, ids, after or "", (), limit + 1)
        rows = tuple(_ledger_row(d) for d in docs[:limit])
        return Page(rows, rows[-1].id if len(docs) > limit else None)

    async def count_below(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], cap: int) -> int:
        self._check_tx(tx, org_id, connector_id)
        seen = set(ids)
        frontier, count = list(seen), 0
        while frontier and count < cap:
            docs = await self._below(tx, org_id, connector_id, frontier, "", list(seen), cap - count)
            frontier = [d["id"] for d in docs]
            seen.update(frontier)
            count += len(frontier)
        return count

    async def depth_below(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], cap: int) -> int:
        self._check_tx(tx, org_id, connector_id)
        seen = set(ids)
        frontier, levels = list(seen), 0
        while frontier and levels < cap:
            docs = await self._below(tx, org_id, connector_id, frontier, "", list(seen), _ALL_ROWS)
            frontier = [d["id"] for d in docs]
            seen.update(frontier)
            levels += bool(frontier)
        return levels

    async def ancestors(self, tx: str, org_id: str, connector_id: str, id: str, cap: int) -> list[LedgerRow]:  # noqa: A002
        self._check_tx(tx, org_id, connector_id)
        found: dict[str, LedgerRow] = {}      # ``id`` itself joins it when there is a loop
        current: str | None = id
        while current is not None and len(found) < cap:
            docs = await self._aql(
                f"""LET row = DOCUMENT("{LEDGER}", @id)
                    FILTER row != null AND row.orgId == @org AND row.connectorId == @connector
                    LET parent = row.pendingContainer != null OR row.pendingParent != null
                        ? row.pendingParent : row.parent
                    FILTER parent != null
                    FOR p IN {LEDGER} {_using("ingest_ledger_external")}
                        FILTER p.orgId == @org AND p.connectorId == @connector AND p.entity == row.entity
                            AND p.externalId == parent
                        LIMIT 1 RETURN p""",
                {"id": current, "org": org_id, "connector": connector_id}, tx,
            )
            current = None
            if docs and docs[0]["id"] not in found:
                current = docs[0]["id"]
                found[current] = _ledger_row(docs[0])
        return list(found.values())

    # --- removing a source ---------------------------------------------------------------------------------------

    async def delete_source_page(self, org_id: str, connector_id: str, limit: int) -> int:
        self._check(org_id, connector_id)
        for attempt in range(1, _DELETE_ATTEMPTS + 1):
            tx = await self.provider.begin_transaction(read=[], write=list(COLLECTIONS), explicit=True)
            try:
                removed = 0
                for collection in COLLECTIONS:
                    if removed < limit:
                        removed += len(await self._aql(
                            f"""FOR d IN {collection} FILTER d.orgId == @org AND d.connectorId == @connector
                                LIMIT @limit REMOVE d IN {collection} RETURN 1""",
                            {"org": org_id, "connector": connector_id, "limit": limit - removed}, tx,
                        ))
                await self.provider.commit_transaction(tx)
                return removed
            except Exception as e:
                with contextlib.suppress(Exception):
                    await self.provider.rollback_transaction(tx)
                if attempt == _DELETE_ATTEMPTS or not self.provider.is_write_conflict(e):
                    raise
                await asyncio.sleep(random.uniform(0.02, 0.05) * attempt)
        raise AssertionError("unreachable: the last attempt raises")
