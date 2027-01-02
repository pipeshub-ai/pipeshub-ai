"""``IngestRows`` on Neo4j (``services/graph_db/ingest_rows.py`` says what each method does).

Neo4j reads what is committed and takes a lock only where a statement writes, so a row or the source is locked by a
write (``_lock``) before it is read or judged. A first write of an id is decided by the unique constraint. ``due*``
and ``usesAll`` are set only while they apply, so their indexes hold no other row.

A lookup by id hides the org and source from the planner (``_OWNED``): with their index usable as well, a planner
without statistics reads every row of the source once per id.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import collection_to_label
from app.connectors.sources.custom_source.model import LedgerRow, SourceState
from app.services.graph_db.ingest_rows import (
    DELTAS,
    INGEST_COLLECTIONS,
    TOTALS,
    DetailsRow,
    ExplicitTransactionsRequired,
    Page,
    RowT,
    SessionRow,
    UploadRow,
)
from app.services.graph_db.neo4j.statements import fill, known_label

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.services.graph_db.ingest_rows import Due, RowKey, UploadState
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

# The labels ``collection_to_label`` gives the collections, which is how an org's erase finds the rows.
LEDGER, DETAILS, SESSIONS, UPLOADS, _WAITING = INGEST_LABELS = (
    "Ingestledger", "Ingestdetails", "Ingestsessions", "Ingestuploads", "Ingestwaiting")
assert INGEST_LABELS == tuple(collection_to_label(c) for c in INGEST_COLLECTIONS)

APP = collection_to_label(CollectionNames.APPS.value)

_DUE = {"deleting": "dueDeleting", "list_job": "dueListJob", "move": "dueMove", "retry": "dueRetry"}

CONSTRAINTS = tuple(
    f"CREATE CONSTRAINT {label.lower()}_id_unique IF NOT EXISTS FOR (n:{label}) REQUIRE n.id IS UNIQUE"
    for label in INGEST_LABELS
)


def _index(label: str, name: str, *fields: str) -> str:
    return f"CREATE INDEX {name} IF NOT EXISTS FOR (n:{label}) ON ({', '.join(f'n.{f}' for f in fields)})"


INDEXES = (
    *(_index(label, f"{label.lower()}_source", "orgId", "connectorId") for label in INGEST_LABELS),
    _index(LEDGER, "ingestledger_key", "orgId", "connectorId", "entity", "id"),
    _index(LEDGER, "ingestledger_external", "orgId", "connectorId", "externalId"),
    *(_index(LEDGER, f"ingestledger_{field.lower()}_id", "orgId", "connectorId", field, "id")
      for field in ("container", "parent", "pendingContainer", "pendingParent")),
    _index(LEDGER, "ingestledger_usesall", "orgId", "connectorId", "usesAll"),
    _index(LEDGER, "ingestledger_old_text", "orgId", "connectorId", "hasOldText", "id"),
    _index(LEDGER, "ingestledger_problem", "orgId", "connectorId", "hasProblem", "id"),
    *(_index(LEDGER, f"ingestledger_{field.lower()}", "orgId", field, "id") for field in _DUE.values()),
    *(_index(LEDGER, f"ingestledger_source_{field.lower()}", "orgId", "connectorId", field, "id")
      for field in _DUE.values()),
    _index(LEDGER, "ingestledger_expires", "orgId", "expiresAt", "id"),
    _index(UPLOADS, "ingestuploads_source_id", "orgId", "connectorId", "id"),
    _index(UPLOADS, "ingestuploads_due", "orgId", "dueUpload", "id"),
    _index(UPLOADS, "ingestuploads_open", "orgId", "openUpload"),
    _index(UPLOADS, "ingestuploads_source_open", "orgId", "connectorId", "openUpload"),
    _index(SESSIONS, "ingestsessions_state", "orgId", "connectorId", "state"),
    _index(SESSIONS, "ingestsessions_expires", "orgId", "expiresAt", "id"),
)

_LOCK = "SET n._lock = true REMOVE n._lock"


def _owned(var: str) -> str:
    return f"coalesce({var}.orgId, '') = $org AND coalesce({var}.connectorId, '') = $connector"


_OF_ORG = "coalesce(n.orgId, '') = $org"


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    return value


# Neo4j has no map or list-of-list property: these are JSON strings.
_JSON = frozenset({"accessClients", "contentClients", "attributes", "facts", "counts"})


def _props(row: object, id_: str) -> dict[str, Any]:
    props: dict[str, Any] = {"id": id_}
    for f in dataclasses.fields(row):
        name, value = _camel(f.name), getattr(row, f.name)
        props[name] = json.dumps(_plain(value)) if name in _JSON and value is not None else value
    return props


def _row(cls: type, props: Mapping) -> Any:  # noqa: ANN401
    values = {}
    for f in dataclasses.fields(cls):
        name = _camel(f.name)
        if name in props:
            values[f.name] = json.loads(props[name]) if name in _JSON else props[name]
    return cls(**values)


def _ledger_row(props: Mapping) -> LedgerRow:
    row = _row(LedgerRow, props)
    return dataclasses.replace(
        row, access_clients=tuple(map(tuple, row.access_clients)), content_clients=tuple(map(tuple, row.content_clients)))


def _ledger_props(row: LedgerRow) -> dict[str, Any]:
    since = row.updated_at or 0
    return _props(row, row.id) | {
        _DUE["deleting"]: since if row.state == "deleting" else None,
        _DUE["list_job"]: since if row.list_job is not None else None,
        _DUE["move"]: since if row.pending_container is not None or row.pending_parent is not None else None,
        _DUE["retry"]: row.retry_at,
        "hasProblem": True if row.state in ("live", "undefined") and (
            row.problem is not None or row.access_state == "unresolved") else None,
        "hasOldText": True if row.old_text else None,
        "usesAll": True if "all" in (row.combine, row.pending_combine) and row.state not in ("deleted", "swept") else None,
    }


def _check(org_id: str, connector_id: str | None = None) -> None:
    if not org_id or connector_id == "":
        raise ValueError("org_id and connector_id must not be empty")


class Neo4jIngestRows:
    def __init__(self, provider: Neo4jProvider) -> None:
        self.provider = provider

    async def _run(self, query: str, tx: str | None = None, **params: object) -> list[dict[str, Any]]:
        return await self.provider.client.execute_query(query, parameters=params, txn_id=tx)

    async def _listing(
        self, label: str, fields: tuple[str, ...], index: str, where: str, tx: str | None = None, *, order: bool = True,
        **params: object,
    ) -> list[dict[str, Any]]:
        """Up to ``$limit`` rows read in the order of one index. Hinted: the unique id index also answers these, and a
        planner that takes it reads every row of the label."""
        match = fill("MATCH (n:<<label>>)", label=known_label(label))
        by = f" ORDER BY {', '.join(f'n.{f}' for f in fields)}" if order else ""
        rest = f"WHERE {where} RETURN properties(n) AS p{by} LIMIT $limit"
        hint = f"USING INDEX SEEK n:{label}({', '.join(fields)})"
        return await self.provider._execute_hinted(
            f"{match} {hint} {rest}", f"{match} {rest}", params, tx, index=index)

    def _in_tx(self, tx: str, org_id: str, connector_id: str | None = None) -> None:
        _check(org_id, connector_id)
        if not tx or not self.provider.opens_explicit_transaction(True):
            raise ExplicitTransactionsRequired("the rows of a custom source need explicit transactions")

    # --- the ledger ----------------------------------------------------------------------------------------------

    async def lock_rows(self, tx: str, org_id: str, connector_id: str, keys: Sequence[RowKey]) -> dict[str, LedgerRow]:
        self._in_tx(tx, org_id, connector_id)
        claims = {k.id: _ledger_props(LedgerRow(org_id, connector_id, k.id, k.entity, k.external_id)) for k in keys}
        rows: dict[str, LedgerRow] = {}
        # A row deleted while this statement waited for its lock comes back with nothing in it: claim it once more.
        # A key still missing then is another source's.
        for _ in range(2):
            missing = [claims[i] for i in sorted(claims) if i not in rows]
            if not missing:
                break
            found = await self._run(
                fill("""UNWIND $rows AS r
                MERGE (n:<<ledger>> {id: r.id}) ON CREATE SET n = r
                WITH n, r WHERE n.orgId = r.orgId AND n.connectorId = r.connectorId
                <<lock>>
                WITH n, r WHERE n.orgId = r.orgId AND n.connectorId = r.connectorId
                RETURN properties(n) AS p""", ledger=known_label(LEDGER), lock=_LOCK),
                tx, rows=missing,
            )
            rows |= {r["p"]["id"]: _ledger_row(r["p"]) for r in found}
        return rows

    async def read_rows(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]) -> dict[str, LedgerRow]:
        self._in_tx(tx, org_id, connector_id)
        found = await self._run(
            fill("MATCH (n:<<ledger>>) WHERE n.id IN $ids AND <<owned>> RETURN properties(n) AS p", ledger=known_label(LEDGER), owned=_owned('n')),
            tx, ids=list(ids), org=org_id, connector=connector_id,
        )
        return {r["p"]["id"]: _ledger_row(r["p"]) for r in found}

    async def delete_rows(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]) -> int:
        self._in_tx(tx, org_id, connector_id)
        removed = 0
        for label in (DETAILS, LEDGER):
            found = await self._run(
                fill("MATCH (n:<<label>>) WHERE n.id IN $ids AND <<owned>> DELETE n RETURN count(*) AS c", label=known_label(label), owned=_owned('n')),
                tx, ids=list(ids), org=org_id, connector=connector_id,
            )
            removed = found[0]["c"] if found else 0
        return removed

    async def mark_unresolved(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], reason: str) -> int:
        self._in_tx(tx, org_id, connector_id)
        found = await self._run(
            fill("""MATCH (n:<<ledger>>) WHERE n.id IN $ids AND <<owned>>
            SET n.accessState = 'unresolved', n.lastError = $reason,
                n.hasProblem = CASE WHEN n.state IN ['live', 'undefined'] THEN true END RETURN count(n) AS c""", ledger=known_label(LEDGER), owned=_owned('n')),
            tx, ids=sorted(ids), org=org_id, connector=connector_id, reason=reason,
        )
        return found[0]["c"] if found else 0

    async def save_rows(self, tx: str, org_id: str, rows: Sequence[LedgerRow]) -> None:
        self._in_tx(tx, org_id)
        if any(r.org_id != org_id for r in rows):
            raise ValueError("a row of another org")
        await self._replace(tx, org_id, LEDGER, [_ledger_props(r) for r in rows])

    async def _replace(self, tx: str, org_id: str, label: str, rows: list[dict[str, Any]]) -> None:
        by_id = {r["id"]: r for r in rows}
        saved = await self._run(
            fill("""UNWIND $rows AS r
            MATCH (n:<<label>> {id: r.id}) WHERE <<of_org>> AND coalesce(n.connectorId, '') = r.connectorId
            // The first write takes the node's lock, so that the round read next is the committed one. A round never
            // goes back, whatever the row saved was read from: a full sync takes a lower one as not sent.
            SET n.id = n.id
            WITH n, r, n.round AS had
            SET n = r
            FOREACH (_ IN CASE WHEN had > r.round THEN [1] ELSE [] END | SET n.round = had)
            RETURN count(n) AS c""", label=known_label(label), of_org=_OF_ORG),
            tx, rows=[by_id[i] for i in sorted(by_id)], org=org_id,
        )
        if (saved[0]["c"] if saved else 0) != len(by_id):
            raise LookupError("a row to save is not there")

    async def _upsert(self, tx: str, org_id: str, label: str, rows: list[dict[str, Any]]) -> None:
        by_id = {r["id"]: r for r in rows}
        await self._run(
            fill("UNWIND $rows AS r MERGE (n:<<label>> {id: r.id}) ON CREATE SET n = r", label=known_label(label)),
            tx, rows=[by_id[i] for i in sorted(by_id)],
        )
        # A row another org or source holds is not replaced, and says so.
        await self._replace(tx, org_id, label, list(by_id.values()))

    async def page(self, org_id: str, connector_id: str, entity: str, after: str | None, limit: int) -> Page[LedgerRow]:
        _check(org_id, connector_id)
        found = await self._listing(
            LEDGER, ("orgId", "connectorId", "entity", "id"), "ingestledger_key",
            "n.orgId = $org AND n.connectorId = $connector AND n.entity = $entity AND n.id > $after",
            org=org_id, connector=connector_id, entity=entity, after=after or "", limit=limit + 1,
        )
        return _paged(found, limit)

    async def page_problems(self, org_id: str, connector_id: str, after: str | None, limit: int) -> Page[LedgerRow]:
        _check(org_id, connector_id)
        found = await self._listing(
            LEDGER, ("orgId", "connectorId", "hasProblem", "id"), "ingestledger_problem",
            "n.orgId = $org AND n.connectorId = $connector AND n.hasProblem = true AND n.id > $after",
            org=org_id, connector=connector_id, after=after or "", limit=limit + 1,
        )
        return _paged(found, limit)

    async def page_due(
        self, org_id: str, what: Due, now_ms: int, after: str | None, limit: int, connector_id: str | None = None
    ) -> Page[LedgerRow]:
        _check(org_id, connector_id)
        field = _DUE[what]
        index = f"ingestledger_{field.lower()}" if connector_id is None else f"ingestledger_source_{field.lower()}"
        return await self._timed(
            LEDGER, field, index, _ledger_row, org_id, after, limit, now_ms if what == "retry" else None, connector_id,
        )

    async def open_deletes(self, tx: str, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        self._in_tx(tx, org_id, connector_id)
        field = _DUE["deleting"]
        found = await self._listing(
            LEDGER, ("orgId", "connectorId", field, "id"), f"ingestledger_source_{field.lower()}",
            f"n.orgId = $org AND n.connectorId = $connector AND n.{field} >= 0 AND n.id IS NOT NULL",
            tx, order=False, org=org_id, connector=connector_id, limit=limit,
        )
        return [_ledger_row(r["p"]) for r in found]

    async def old_texts(self, tx: str, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        self._in_tx(tx, org_id, connector_id)
        found = await self._listing(
            LEDGER, ("orgId", "connectorId", "hasOldText", "id"), "ingestledger_old_text",
            "n.orgId = $org AND n.connectorId = $connector AND n.hasOldText = true AND n.id IS NOT NULL",
            tx, order=False, org=org_id, connector=connector_id, limit=limit,
        )
        return [_ledger_row(r["p"]) for r in found]

    async def page_expired(self, org_id: str, now_ms: int, after: str | None, limit: int) -> Page[LedgerRow]:
        _check(org_id)
        return await self._timed(
            LEDGER, "expiresAt", "ingestledger_expires", _ledger_row, org_id, after, limit, now_ms, only="n.retryAt IS NULL",
        )

    async def _timed(
        self, label: str, field: str, index: str, build: Callable[[Mapping], RowT], org_id: str, after: str | None,
        limit: int, until: int | None, connector_id: str | None = None, only: str | None = None,
    ) -> Page[RowT]:
        """One org's rows that have ``field``, by it and then id; ``after`` is "<value>:<id>" of the last one.

        The rows left at the last one's value, then the later values: one range of the index each, so rows that
        share a value are not read over again for every page."""
        at, _, last = (after or "").partition(":")
        bound = "" if until is None else f" AND n.{field} <= $until"
        if only:
            bound += f" AND {only}"
        source = () if connector_id is None else ("connectorId",)
        of_source = "" if connector_id is None else "n.connectorId = $connector AND "
        fields = ("orgId", *source, field, "id")
        ranges = [f"n.{field} > $at AND n.id IS NOT NULL"] if after else [f"n.{field} >= 0 AND n.id IS NOT NULL"]
        if after:
            ranges.insert(0, f"n.{field} = $at AND n.id > $last")
        found: list[dict[str, Any]] = []
        for wanted in ranges:
            if len(found) <= limit:
                found += await self._listing(
                    label, fields, index, f"n.orgId = $org AND {of_source}{wanted}{bound}",
                    org=org_id, connector=connector_id, at=int(at) if at else 0, last=last, until=until,
                    limit=limit + 1 - len(found),
                )
        kept = found[:limit]
        cursor = f"{kept[-1]['p'][field]}:{kept[-1]['p']['id']}" if len(found) > limit else None
        return Page(tuple(build(r["p"]) for r in kept), cursor)

    # --- the source's app document -------------------------------------------------------------------------------

    async def touch_source(self, tx: str, org_id: str, connector_id: str, deltas: Mapping[str, int]) -> SourceState | None:
        self._in_tx(tx, org_id, connector_id)
        if unknown := set(deltas) - set(DELTAS):
            raise ValueError(f"not a counter of a source: {sorted(unknown)}")
        match = fill("MATCH (n:<<app>> {id: $connector}) WHERE n.orgId = $org", app=known_label(APP))
        found = await self._run(
            f"{match} {_LOCK} SET n.ingestSeq = coalesce(n.ingestSeq, 0) + 1 RETURN properties(n) AS p",
            tx, org=org_id, connector=connector_id,
        )
        if not found:
            return None
        app = found[0]["p"]
        totals = json.loads(app.get("ingestTotals") or "{}")
        removing = app.get("removingLists") or 0
        left = app.get("removalsLeft") or 0
        changes: dict[str, Any] = {}
        if counted := {k: v for k, v in deltas.items() if k in TOTALS}:
            totals |= {k: totals.get(k, 0) + v for k, v in counted.items()}
            changes["ingestTotals"] = json.dumps(totals)
        if "removing_lists" in deltas:
            removing += deltas["removing_lists"]
            changes["removingLists"] = removing
        if "removals_left" in deltas:
            left += deltas["removals_left"]
            changes["removalsLeft"] = left
        round_ = app.get("ingestRound") or 0
        if "round" in deltas:
            round_ += deltas["round"]
            changes["ingestRound"] = round_
        if changes:
            await self._run(f"{match} SET n += $changes", tx, org=org_id, connector=connector_id, changes=changes)
        return SourceState(
            status=app.get("status") or "",
            mode=app.get("ingestMode") or "",
            paused=app.get("isActive") is False,
            org_grants=bool(app.get("orgGrantsAllowed")),
            credentials=tuple(app.get("ingestCredentials") or ()),
            removing_lists=removing,
            removals_left=left,
            item_limit=app.get("ingestItemLimit"),
            round=round_,
            resync_required=bool(app.get("resyncRequired")),
            restore_id=app.get("restoreId"),
            totals=totals,
        )

    # --- details -------------------------------------------------------------------------------------------------

    async def read_details(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]) -> dict[str, DetailsRow]:
        self._in_tx(tx, org_id, connector_id)
        found = await self._run(
            fill("MATCH (n:<<details>>) WHERE n.id IN $ids AND <<owned>> RETURN properties(n) AS p", details=known_label(DETAILS), owned=_owned('n')),
            tx, ids=list(ids), org=org_id, connector=connector_id,
        )
        return {r["p"]["id"]: _row(DetailsRow, r["p"]) for r in found}

    async def save_details(self, tx: str, org_id: str, rows: Sequence[DetailsRow]) -> None:
        self._in_tx(tx, org_id)
        if any(r.org_id != org_id for r in rows):
            raise ValueError("a row of another org")
        await self._upsert(tx, org_id, DETAILS, [_props(r, r.id) for r in rows])

    # --- uploads -------------------------------------------------------------------------------------------------

    async def add_uploads(self, tx: str, org_id: str, rows: Sequence[UploadRow]) -> None:
        self._in_tx(tx, org_id)
        if any(r.org_id != org_id or not r.connector_id for r in rows):
            raise ValueError("a row of another org, or of no source")
        await self._run(
            fill("UNWIND $rows AS r CREATE (n:<<uploads>>) SET n = r", uploads=known_label(UPLOADS)),
            tx, rows=[
                _props(r, r.upload_id) | {
                    "dueUpload": None if r.state == "kept" else r.updated_at,
                    # Only while it is neither kept nor on its way out, so the totals read no other row.
                    "openUpload": True if r.state in ("waiting", "ready") else None,
                }
                for r in rows
            ],
        )

    async def read_uploads(
        self, tx: str, org_id: str, connector_id: str, upload_ids: Sequence[str]
    ) -> dict[str, UploadRow]:
        self._in_tx(tx, org_id, connector_id)
        found = await self._run(
            fill("MATCH (n:<<uploads>>) WHERE n.id IN $ids AND <<owned>> RETURN properties(n) AS p", uploads=known_label(UPLOADS), owned=_owned('n')),
            tx, ids=list(upload_ids), org=org_id, connector=connector_id,
        )
        return {r["p"]["id"]: _row(UploadRow, r["p"]) for r in found}

    async def source_uploads(
        self, tx: str, org_id: str, connector_id: str, after: str | None, limit: int
    ) -> list[UploadRow]:
        self._in_tx(tx, org_id, connector_id)
        found = await self._listing(
            UPLOADS, ("orgId", "connectorId", "id"), "ingestuploads_source_id",
            "n.orgId = $org AND n.connectorId = $connector AND n.id > $after",
            tx, org=org_id, connector=connector_id, after=after or "", limit=limit,
        )
        return [_row(UploadRow, r["p"]) for r in found]

    async def delete_uploads(self, tx: str, org_id: str, connector_id: str, upload_ids: Sequence[str]) -> int:
        self._in_tx(tx, org_id, connector_id)
        # Locked, then judged: one that stopped being ``removing`` meanwhile stays.
        found = await self._run(
            fill("""MATCH (n:<<uploads>>) WHERE n.id IN $ids AND <<owned>>
            <<lock>>
            WITH n WHERE n.state = 'removing' DELETE n RETURN count(*) AS c""", uploads=known_label(UPLOADS), owned=_owned('n'), lock=_LOCK),
            tx, ids=list(upload_ids), org=org_id, connector=connector_id,
        )
        return found[0]["c"] if found else 0

    async def upload_totals(self, org_id: str, connector_id: str | None) -> tuple[int, int]:
        _check(org_id, connector_id)
        source = () if connector_id is None else ("connectorId",)
        of_source = "" if connector_id is None else "n.connectorId = $connector AND "
        fields = ("orgId", *source, "openUpload")
        index = "ingestuploads_open" if connector_id is None else "ingestuploads_source_open"
        match = fill("MATCH (n:<<uploads>>)", uploads=known_label(UPLOADS))
        rest = f"WHERE n.orgId = $org AND {of_source}n.openUpload = true RETURN count(n) AS c, sum(coalesce(n.size, 0)) AS s"
        hint = f"USING INDEX SEEK n:{UPLOADS}({', '.join(fields)})"
        found = await self.provider._execute_hinted(
            f"{match} {hint} {rest}", f"{match} {rest}", {"org": org_id, "connector": connector_id}, None, index=index)
        return (found[0]["c"], found[0]["s"]) if found else (0, 0)

    async def page_unfinished_uploads(self, org_id: str, updated_before_ms: int, limit: int) -> list[UploadRow]:
        _check(org_id)
        found = await self._listing(
            UPLOADS, ("orgId", "dueUpload", "id"), "ingestuploads_due",
            "n.orgId = $org AND n.dueUpload < $before AND n.id IS NOT NULL",
            org=org_id, before=updated_before_ms, limit=limit,
        )
        return [_row(UploadRow, r["p"]) for r in found]

    async def move_upload(
        self, tx: str, org_id: str, connector_id: str, upload_id: str, expect: UploadState, to: UploadState, /,
        **fields: object
    ) -> bool:
        self._in_tx(tx, org_id, connector_id)
        settable = {f.name for f in dataclasses.fields(UploadRow)} - {"org_id", "connector_id", "upload_id", "owner_id", "state"}
        if unknown := set(fields) - settable:
            raise ValueError(f"not a field a move sets: {sorted(unknown)}")
        changes = {_camel(k): v for k, v in fields.items()} | {"state": to}
        moved = await self._run(
            fill("""MATCH (n:<<uploads>> {id: $id}) WHERE <<owned>>
            <<lock>>
            WITH n WHERE n.state = $expect
            SET n += $changes
            SET n.dueUpload = CASE WHEN n.state = 'kept' THEN null ELSE n.updatedAt END,
                n.openUpload = CASE WHEN n.state IN ['waiting', 'ready'] THEN true ELSE null END
            RETURN count(n) AS c""", uploads=known_label(UPLOADS), owned=_owned('n'), lock=_LOCK),
            tx, id=upload_id, org=org_id, connector=connector_id, expect=expect, changes=changes,
        )
        return bool(moved and moved[0]["c"])

    # --- sessions ------------------------------------------------------------------------------------------------

    async def list_sessions(self, tx: str, org_id: str, connector_id: str) -> list[SessionRow]:
        self._in_tx(tx, org_id, connector_id)
        found = await self._run(
            fill("""MATCH (n:<<sessions>>) WHERE n.orgId = $org AND n.connectorId = $connector
            RETURN properties(n) AS p ORDER BY n.round, n.id""", sessions=known_label(SESSIONS)),
            tx, org=org_id, connector=connector_id,
        )
        return [_row(SessionRow, r["p"]) for r in found]

    async def lock_session(self, tx: str, org_id: str, connector_id: str) -> SessionRow | None:
        self._in_tx(tx, org_id, connector_id)
        found = await self._run(
            fill("""MATCH (n:<<sessions>>) WHERE n.orgId = $org AND n.connectorId = $connector AND n.state = 'open'
            <<lock>>
            WITH n WHERE n.state = 'open'
            RETURN properties(n) AS p ORDER BY n.id LIMIT 1""", sessions=known_label(SESSIONS), lock=_LOCK),
            tx, org=org_id, connector=connector_id,
        )
        return _row(SessionRow, found[0]["p"]) if found else None

    async def save_session(self, tx: str, org_id: str, row: SessionRow) -> None:
        self._in_tx(tx, org_id, row.connector_id)
        if row.org_id != org_id:
            raise ValueError("a row of another org")
        await self._upsert(tx, org_id, SESSIONS, [_props(row, row.session_id)])

    async def page_expired_sessions(
        self, org_id: str, now_ms: int, after: str | None, limit: int
    ) -> Page[SessionRow]:
        _check(org_id)
        return await self._timed(
            SESSIONS, "expiresAt", "ingestsessions_expires", lambda p: _row(SessionRow, p), org_id, after, limit, now_ms)

    async def delete_sessions(self, tx: str, org_id: str, session_ids: Sequence[str], now_ms: int) -> int:
        self._in_tx(tx, org_id)
        found = await self._run(
            fill("""MATCH (n:<<sessions>>) WHERE n.id IN $ids AND <<of_org>>
            <<lock>>
            WITH n WHERE n.state <> 'open' AND n.expiresAt <= $now
            DELETE n RETURN count(*) AS c""", sessions=known_label(SESSIONS), of_org=_OF_ORG, lock=_LOCK),
            tx, ids=list(session_ids), org=org_id, now=now_ms,
        )
        return found[0]["c"] if found else 0

    async def source_uses_all(self, tx: str, org_id: str, connector_id: str) -> bool:
        self._in_tx(tx, org_id, connector_id)
        found = await self._listing(
            LEDGER, ("orgId", "connectorId", "usesAll"), "ingestledger_usesall",
            "n.orgId = $org AND n.connectorId = $connector AND n.usesAll = true",
            tx, order=False, org=org_id, connector=connector_id, limit=1,
        )
        return bool(found)

    # --- what is under what --------------------------------------------------------------------------------------

    async def _below(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], after: str, seen: Sequence[str],
        limit: int | None,
    ) -> list[dict[str, Any]]:
        def branch(field: str, extra: str) -> tuple[str, str]:
            # By the whole index key: only then is it read in order and left at the limit.
            ordered = "" if limit is None else f" ORDER BY n.orgId, n.connectorId, n.{field}, n.id LIMIT $limit"
            head = fill("MATCH (n:<<ledger>>)", ledger=known_label(LEDGER))
            where = (
                f"WHERE n.orgId = $org AND n.connectorId = $connector AND n.{field} = up.externalId AND n.id > $after "
                f"AND {extra} AND n.state IN ['live', 'deleting'] AND NOT n.id IN $seen RETURN n{ordered}"
            )
            hint = f"USING INDEX SEEK n:{LEDGER}(orgId, connectorId, {field}, id)"
            return f"{head} {hint} {where}", f"{head} {where}"

        # A row with a pending place is under that place only.
        linked = "n.pendingContainer IS NULL AND n.pendingParent IS NULL"
        branches = (
            branch("pendingContainer", "up.entity = 'container'"),
            branch("pendingParent", "n.entity = up.entity"),
            branch("container", f"up.entity = 'container' AND {linked}"),
            branch("parent", f"n.entity = up.entity AND {linked}"),
        )
        hinted, plain = (
            fill("""MATCH (up:<<ledger>>) WHERE up.id IN $ids AND <<owned>>
            CALL (up) { <<branches>> }
            WITH DISTINCT n
            RETURN properties(n) AS p ORDER BY n.id<<page>>""", ledger=known_label(LEDGER), owned=_owned('up'), branches=" UNION ".join(fill("CALL (up) { <<branch>> } RETURN n", branch=b[i]) for b in branches), page="" if limit is None else " LIMIT $limit")
            for i in (0, 1)
        )
        return await self.provider._execute_hinted(
            hinted, plain,
            {"ids": list(ids), "org": org_id, "connector": connector_id, "after": after, "seen": list(seen), "limit": limit},
            tx, index="ingestledger_container_id",
        )

    async def children(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], after: str | None, limit: int
    ) -> Page[LedgerRow]:
        self._in_tx(tx, org_id, connector_id)
        return _paged(await self._below(tx, org_id, connector_id, ids, after or "", (), limit + 1), limit)

    async def count_below(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], cap: int) -> int:
        self._in_tx(tx, org_id, connector_id)
        seen, level, count = set(ids), list(ids), 0
        while level and count < cap:
            found = await self._below(tx, org_id, connector_id, level, "", sorted(seen), cap - count)
            level = [r["p"]["id"] for r in found]
            seen.update(level)
            count += len(level)
        return count

    async def depth_below(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], cap: int) -> int:
        self._in_tx(tx, org_id, connector_id)
        seen, level, depth = set(ids), list(ids), 0
        while level and depth < cap:
            found = await self._below(tx, org_id, connector_id, level, "", sorted(seen), None)
            level = [r["p"]["id"] for r in found]
            seen.update(level)
            depth += bool(level)
        return depth

    async def ancestors(self, tx: str, org_id: str, connector_id: str, id: str, cap: int) -> list[LedgerRow]:  # noqa: A002
        self._in_tx(tx, org_id, connector_id)
        head = fill("MATCH (low:<<ledger>>) WHERE low.id IN $ids AND <<owned>>", ledger=known_label(LEDGER), owned=_owned('low')) + """
            WITH low, CASE WHEN low.pendingContainer IS NULL AND low.pendingParent IS NULL
                           THEN low.parent ELSE low.pendingParent END AS above
            WHERE above IS NOT NULL
            """ + fill("MATCH (n:<<ledger>>)", ledger=known_label(LEDGER))
        where = """WHERE n.orgId = $org AND n.connectorId = $connector AND n.externalId = above AND n.entity = low.entity
            RETURN properties(n) AS p ORDER BY n.id LIMIT $limit"""
        hint = f"USING INDEX SEEK n:{LEDGER}(orgId, connectorId, externalId)"
        above: list[LedgerRow] = []
        level = [id]
        while level and len(above) < cap:
            found = await self.provider._execute_hinted(
                f"{head} {hint} {where}", f"{head} {where}",
                {"ids": level, "org": org_id, "connector": connector_id, "limit": cap - len(above)},
                tx, index="ingestledger_external",
            )
            rows = [_ledger_row(r["p"]) for r in found]
            above += rows
            level = [r.id for r in rows]
        return above

    # --- removing a source ---------------------------------------------------------------------------------------

    async def delete_source_page(self, org_id: str, connector_id: str, limit: int) -> int:
        _check(org_id, connector_id)
        removed = 0
        for label in INGEST_LABELS:
            if removed >= limit:
                break
            found = await self._run(
                fill("""MATCH (n:<<label>>) WHERE n.orgId = $org AND n.connectorId = $connector
                WITH n LIMIT $limit DELETE n RETURN count(*) AS c""", label=known_label(label)),
                org=org_id, connector=connector_id, limit=limit - removed,
            )
            removed += found[0]["c"] if found else 0
        return removed


def _paged(found: list[dict[str, Any]], limit: int) -> Page[LedgerRow]:
    """``found`` holds up to ``limit + 1`` rows in order: the extra one says there is more."""
    rows = tuple(_ledger_row(r["p"]) for r in found[:limit])
    return Page(rows, rows[-1].id if len(found) > limit else None)
