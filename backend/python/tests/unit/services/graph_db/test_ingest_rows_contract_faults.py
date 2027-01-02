"""The row store's shared suite, run against an in-memory store: it must pass on a correct one, and each seeded
fault must make some case fail. A case that passes whatever the store does is no case."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.custom_source.model import LedgerRow, SourceState
from app.services.graph_db.ingest_rows import (
    DELTAS,
    TOTALS,
    ExplicitTransactionsRequired,
    Page,
    SessionRow,
    UploadRow,
)
from tests.integration.graph_db import ingest_rows_contract as contract

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

LEDGER, DETAILS, UPLOADS, SESSIONS, APPS = "ledger", "details", "uploads", "sessions", "apps"


class _Tx:
    """Read committed: writes are seen by others at commit, and a written or locked key waits."""

    def __init__(self) -> None:
        self.writes: dict[tuple[str, str], object] = {}      # None: deleted
        self.locks: list[asyncio.Lock] = []


class _Db:
    def __init__(self) -> None:
        self.tables: dict[str, dict[str, object]] = {t: {} for t in (LEDGER, DETAILS, UPLOADS, SESSIONS, APPS)}
        self.locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.txs: dict[str, _Tx] = {}
        self.reads = 0

    async def lock(self, tx: str, table: str, key: str) -> None:
        lock = self.locks.setdefault((table, key), asyncio.Lock())
        if lock not in self.txs[tx].locks:
            await lock.acquire()
            self.txs[tx].locks.append(lock)

    def get(self, table: str, key: str, tx: str | None = None) -> object:
        if tx and (table, key) in self.txs[tx].writes:
            return self.txs[tx].writes[table, key]
        return self.tables[table].get(key)

    def rows(self, table: str, tx: str | None = None) -> list:
        merged = dict(self.tables[table])
        if tx:
            merged |= {k: v for (t, k), v in self.txs[tx].writes.items() if t == table}
        return [v for v in merged.values() if v is not None]

    def end(self, tx: str, *, keep: bool) -> None:
        done = self.txs.pop(tx)
        for (table, key), value in done.writes.items() if keep else ():
            if value is None:
                self.tables[table].pop(key, None)
            else:
                self.tables[table][key] = value
        for lock in done.locks:
            lock.release()


class _Provider:
    def __init__(self, db: _Db) -> None:
        self.db, self.seq = db, 0

    def opens_explicit_transaction(self, explicit: bool) -> bool:
        return explicit

    async def begin_transaction(self, **_: object) -> str:
        self.seq += 1
        self.db.txs[str(self.seq)] = _Tx()
        return str(self.seq)

    async def commit_transaction(self, tx: str) -> None:
        self.db.end(tx, keep=True)

    async def rollback_transaction(self, tx: str) -> None:
        self.db.end(tx, keep=False)

    def is_write_conflict(self, _: Exception) -> bool:
        return False

    is_transient_error = is_write_conflict

    async def batch_upsert_nodes(self, docs: list[dict], collection: str) -> bool:
        for doc in docs:
            self.db.tables[collection][doc["id"]] = dict(doc)
        return True

    async def get_document(self, key: str, collection: str, **_: object) -> dict | None:
        return self.db.get(collection, key)

    async def delete_nodes(self, keys: list[str], collection: str) -> None:
        for key in keys:
            self.db.tables[collection].pop(key, None)

    async def _write_app(self, key: str, changes: dict, expected: dict, transaction: str | None) -> bool:
        tx = transaction or await self.begin_transaction()
        await self.db.lock(tx, APPS, key)
        app = self.db.get(APPS, key, tx)
        ok = app is not None and all(app.get(k) == v for k, v in expected.items())
        if ok:
            self.db.txs[tx].writes[APPS, key] = {**app, **changes}
        if transaction is None:
            self.db.end(tx, keep=True)
        return ok

    async def update_node(self, key: str, _collection: str, changes: dict, transaction: str | None = None) -> bool:
        return await self._write_app(key, changes, {}, transaction)

    async def update_node_fields_if_match(
        self, key: str, _collection: str, changes: dict, expected: dict, transaction: str | None = None
    ) -> bool:
        return await self._write_app(key, changes, expected, transaction)


def _place(row: LedgerRow) -> tuple[str | None, str | None]:
    pending = (row.pending_container, row.pending_parent)
    return pending if pending != (None, None) else (row.container, row.parent)


def _timed(rows: list, at: Callable, ident: Callable, after: str | None, limit: int) -> Page:
    value, _, last = (after or "").partition(":")
    ordered = sorted((r for r in rows if not after or (at(r), ident(r)) > (int(value), last)),
                     key=lambda r: (at(r), ident(r)))
    kept = ordered[:limit]
    return Page(tuple(kept), f"{at(kept[-1])}:{ident(kept[-1])}" if len(ordered) > limit else None)


class _Store:
    """A correct store, unless ``fault`` names what it does wrong."""

    def __init__(self, db: _Db, provider: _Provider, fault: str = "") -> None:
        self.db, self.provider, self.fault = db, provider, fault

    def _check(self, org: str, connector: str | None = None) -> None:
        if not org or connector == "":
            raise ValueError("empty")

    def _in_tx(self, org: str, connector: str | None = None) -> None:
        self._check(org, connector)
        if not self.provider.opens_explicit_transaction(True):
            raise ExplicitTransactionsRequired("no transaction")

    def _all(self, table: str, org: str, connector: str | None = None, tx: str | None = None) -> list:
        found = [r for r in self.db.rows(table, tx)
                 if r.org_id == org and (connector is None or r.connector_id == connector)]
        self.db.reads += len(found)
        return found

    def _write(self, tx: str, table: str, key: str, value: object) -> None:
        self.db.txs[tx].writes[table, key] = value

    async def _put(self, tx: str, org: str, table: str, key: str, row: object) -> None:
        if row.org_id != org:
            raise ValueError("a row of another org")
        await self.db.lock(tx, table, key)
        there = self.db.get(table, key, tx)
        if there and (there.org_id, there.connector_id) != (row.org_id, row.connector_id) \
                and self.fault != f"takes_over_{table}":
            raise LookupError("taken")
        self._write(tx, table, key, row)

    async def lock_rows(self, tx: str, org: str, connector: str, keys: list) -> dict:
        self._in_tx(org, connector)
        out = {}
        for k in sorted(keys, key=lambda k: k.id):
            await self.db.lock(tx, LEDGER, k.id)
            row = self.db.get(LEDGER, k.id, tx)
            if row is None:
                row = LedgerRow(org, connector, k.id, k.entity, k.external_id)
                self._write(tx, LEDGER, k.id, row)
            if (row.org_id, row.connector_id) == (org, connector):
                out[k.id] = row
        return out

    async def read_rows(self, tx: str, org: str, connector: str, ids: list) -> dict:
        self._in_tx(org, connector)
        return {r.id: r for r in self._all(LEDGER, org, connector, tx) if r.id in ids}

    async def save_rows(self, tx: str, org: str, rows: list) -> None:
        self._in_tx(org)
        if any(r.org_id != org for r in rows):
            raise ValueError("a row of another org")
        for row in rows:
            there = self.db.get(LEDGER, row.id, tx)
            if there is None or (there.org_id, there.connector_id) != (org, row.connector_id):
                raise LookupError("not there")
            self._write(tx, LEDGER, row.id, dataclasses.replace(row, round=max(there.round, row.round)))

    async def mark_unresolved(self, tx: str, org: str, connector: str, ids: list, reason: str) -> int:
        self._in_tx(org, connector)
        mine = [r for r in self._all(LEDGER, org, connector, tx) if r.id in ids]
        for row in mine:
            self._write(tx, LEDGER, row.id, dataclasses.replace(row, access_state="unresolved", last_error=reason))
        return len(mine)

    async def delete_rows(self, tx: str, org: str, connector: str, ids: list) -> int:
        self._in_tx(org, connector)
        mine = [r.id for r in self._all(LEDGER, org, connector, tx) if r.id in ids]
        for ident in mine:
            self._write(tx, LEDGER, ident, None)
            if self.fault != "keeps_details":
                self._write(tx, DETAILS, ident, None)
        return len(mine)

    async def touch_source(self, tx: str, org: str, connector: str, deltas: dict) -> SourceState | None:
        self._in_tx(org, connector)
        if set(deltas) - set(DELTAS):
            raise ValueError("not a counter of a source")
        stale = self.db.get(APPS, connector, tx)
        await self.db.lock(tx, APPS, connector)
        app = self.db.get(APPS, connector, tx)
        if app is None or app["orgId"] != org:
            return None
        read = stale if self.fault == "status_read_before_the_lock" else app
        counted = stale if self.fault == "totals_read_before_the_lock" else app
        totals = {**(counted.get("ingestTotals") or {})}
        totals |= {k: totals.get(k, 0) + v for k, v in deltas.items() if k in TOTALS}
        removing = (counted.get("removingLists") or 0) + deltas.get("removing_lists", 0)
        left = (counted.get("removalsLeft") or 0) + deltas.get("removals_left", 0)
        round_ = (counted.get("ingestRound") or 0) + deltas.get("round", 0)
        self._write(tx, APPS, connector, {
            **app, "ingestSeq": (app.get("ingestSeq") or 0) + 1, "ingestTotals": totals, "removingLists": removing,
            "removalsLeft": left, "ingestRound": round_,
        })
        return SourceState(
            status=read.get("status") or "", mode=app.get("ingestMode") or "", paused=app.get("isActive") is False,
            org_grants=bool(app.get("orgGrantsAllowed")), credentials=tuple(app.get("ingestCredentials") or ()),
            removing_lists=removing, removals_left=left, item_limit=app.get("ingestItemLimit"), round=round_,
            resync_required=bool(app.get("resyncRequired")), restore_id=app.get("restoreId"), totals=totals,
        )

    async def read_details(self, tx: str, org: str, connector: str, ids: list) -> dict:
        self._in_tx(org, connector)
        return {r.id: r for r in self._all(DETAILS, org, tx=tx) if r.id in ids and r.connector_id == connector}

    async def save_details(self, tx: str, org: str, rows: list) -> None:
        self._in_tx(org)
        for row in rows:
            await self._put(tx, org, DETAILS, row.id, row)

    async def page(self, org: str, connector: str, entity: str, after: str | None, limit: int) -> Page:
        self._check(org, connector)
        rows = sorted((r for r in self.db.rows(LEDGER)
                       if (r.org_id, r.connector_id, r.entity) == (org, connector, entity) and r.id > (after or "")),
                      key=lambda r: r.id)
        kept = rows[:limit]
        self.db.reads += len(kept)
        return Page(tuple(kept), kept[-1].id if len(rows) > limit else None)

    async def page_due(
        self, org: str, what: str, now: int, after: str | None, limit: int, connector: str | None = None
    ) -> Page:
        self._check(org, connector) if connector is not None else self._check(org)
        due = {"deleting": lambda r: r.state == "deleting", "list_job": lambda r: r.list_job is not None,
               "move": lambda r: _place_pending(r), "retry": lambda r: r.retry_at is not None and r.retry_at <= now}[what]
        at = (lambda r: r.retry_at) if what == "retry" else (lambda r: r.updated_at or 0)
        rows = [r for r in self.db.rows(LEDGER)
                if r.org_id == org and due(r) and connector in (None, r.connector_id)]
        page = _timed(rows, at, lambda r: r.id, after, limit)
        self.db.reads += len(page.rows)
        return Page(page.rows, None) if self.fault == "due_has_no_next" else page

    async def open_deletes(self, tx: str, org: str, connector: str, limit: int) -> list:
        self._in_tx(org, connector)
        found = [r for r in self.db.rows(LEDGER, tx)
                 if (r.org_id, r.connector_id, r.state) == (org, connector, "deleting")][:limit]
        self.db.reads += len(found)
        return found

    async def old_texts(self, tx: str, org: str, connector: str, limit: int) -> list:
        self._in_tx(org, connector)
        found = [r for r in self.db.rows(LEDGER, tx)
                 if (r.org_id, r.connector_id, r.old_text) == (org, connector, True)][:limit]
        self.db.reads += len(found)
        return found

    async def page_expired(self, org: str, now: int, after: str | None, limit: int) -> Page:
        self._check(org)
        rows = [
            r for r in self.db.rows(LEDGER)
            if r.org_id == org and r.retry_at is None and r.expires_at is not None and r.expires_at <= now
        ]
        page = _timed(rows, lambda r: r.expires_at, lambda r: r.id, after, limit)
        self.db.reads += len(page.rows)
        return page

    async def add_uploads(self, tx: str, org: str, rows: list) -> None:
        self._in_tx(org)
        for row in rows:
            if row.org_id != org:
                raise ValueError("a row of another org")
            if self.db.get(UPLOADS, row.upload_id, tx) and self.fault != f"takes_over_{UPLOADS}":
                raise LookupError("taken")
            await self._put(tx, org, UPLOADS, row.upload_id, row)

    async def read_uploads(self, tx: str, org: str, connector: str, ids: list) -> dict:
        self._in_tx(org, connector)
        return {r.upload_id: r for r in self._all(UPLOADS, org, tx=tx)
                if r.upload_id in ids and r.connector_id == connector}

    async def delete_uploads(self, tx: str, org: str, connector: str, ids: list) -> int:
        self._in_tx(org, connector)
        anyone = self.fault == "deletes_across_orgs"
        mine = [r.upload_id for r in (self.db.rows(UPLOADS, tx) if anyone else self._all(UPLOADS, org, tx=tx))
                if r.upload_id in ids and r.connector_id == connector
                and (r.state == "removing" or self.fault == "deletes_any_upload")]
        for ident in mine:
            self._write(tx, UPLOADS, ident, None)
        return len(mine)

    async def upload_totals(self, org: str, connector: str | None) -> tuple[int, int]:
        self._check(org, connector) if connector is not None else self._check(org)
        found = [r for r in self.db.rows(UPLOADS)
                 if r.org_id == org and connector in (None, r.connector_id) and r.state in ("waiting", "ready")]
        self.db.reads += len(found)
        return len(found), sum(r.size or 0 for r in found)

    async def page_unfinished_uploads(self, org: str, before: int, limit: int) -> list:
        self._check(org)
        rows = sorted((r for r in self.db.rows(UPLOADS)
                       if r.org_id == org and r.state != "kept" and r.updated_at < before),
                      key=lambda r: (r.updated_at, r.upload_id))[:limit]
        self.db.reads += len(rows)
        return rows

    async def move_upload(
        self, tx: str, org: str, connector: str, ident: str, expect: str, to: str, /, **fields: object
    ) -> bool:
        self._in_tx(org, connector)
        if set(fields) - ({f.name for f in dataclasses.fields(UploadRow)}
                          - {"org_id", "connector_id", "upload_id", "owner_id", "state"}):
            raise ValueError("not a field a move sets")
        await self.db.lock(tx, UPLOADS, ident)
        row = self.db.get(UPLOADS, ident, tx)
        if row is None or (row.org_id, row.connector_id) != (org, connector) or row.state != expect:
            return False
        self._write(tx, UPLOADS, ident, dataclasses.replace(row, state=to, **fields))
        return True

    async def lock_session(self, tx: str, org: str, connector: str) -> SessionRow | None:
        self._in_tx(org, connector)
        for found in sorted(self._all(SESSIONS, org, connector, tx), key=lambda r: r.session_id):
            if found.state != "open":
                continue
            if self.fault == "session_is_not_locked":
                return found
            await self.db.lock(tx, SESSIONS, found.session_id)
            row = self.db.get(SESSIONS, found.session_id, tx)
            return row if row.state == "open" else None
        return None

    async def save_session(self, tx: str, org: str, row: SessionRow) -> None:
        self._in_tx(org, row.connector_id)
        await self._put(tx, org, SESSIONS, row.session_id, row)

    async def page_expired_sessions(self, org: str, now: int, after: str | None, limit: int) -> Page:
        self._check(org)
        rows = [r for r in self.db.rows(SESSIONS)
                if r.org_id == org and r.expires_at is not None and r.expires_at <= now]
        return _timed(rows, lambda r: r.expires_at, lambda r: r.session_id, after, limit)

    async def delete_sessions(self, tx: str, org: str, ids: list, now: int) -> int:
        self._in_tx(org)
        rows = self.db.rows(SESSIONS, tx) if self.fault == "deletes_across_orgs" else self._all(SESSIONS, org, tx=tx)
        mine = [r.session_id for r in rows
                if r.session_id in ids and r.state != "open" and r.expires_at is not None and r.expires_at <= now]
        for ident in mine:
            self._write(tx, SESSIONS, ident, None)
        return len(mine)

    async def source_uses_all(self, tx: str, org: str, connector: str) -> bool:
        self._in_tx(org, connector)
        return any("all" in (r.combine, r.pending_combine) and r.state not in ("deleted", "swept")
                   for r in self._all(LEDGER, org, connector, tx))

    def _below(self, tx: str, org: str, connector: str, ids: list) -> list[LedgerRow]:
        rows = self._all(LEDGER, org, connector, tx)
        ups = [r for r in rows if r.id in ids]
        found = {}
        for up in ups:
            for row in rows:
                container, parent = _place(row)
                if row.state in ("live", "deleting") and (
                    (up.entity == "container" and container == up.external_id)
                    or (row.entity == up.entity and parent == up.external_id)
                ):
                    found[row.id] = row
        self.db.reads += len(found) - len(rows)      # a real store reads by index, not the source
        return sorted(found.values(), key=lambda r: r.id)

    async def children(self, tx: str, org: str, connector: str, ids: list, after: str | None, limit: int) -> Page:
        self._in_tx(org, connector)
        before = self.db.reads
        rows = [r for r in self._below(tx, org, connector, ids) if r.id > (after or "")]
        # A store with its indexes reads one page of them.
        self.db.reads = before + min(len(rows), limit + 1)
        return Page(tuple(rows[:limit]), rows[limit - 1].id if len(rows) > limit else None)

    def _walk(self, tx: str, org: str, connector: str, ids: list) -> list[list[str]]:
        seen, level, levels = set(ids), list(ids), []
        while level:
            level = [r.id for r in self._below(tx, org, connector, level) if r.id not in seen]
            seen.update(level)
            levels += [level] if level else []
        return levels

    async def count_below(self, tx: str, org: str, connector: str, ids: list, cap: int) -> int:
        self._in_tx(org, connector)
        return min(cap, sum(map(len, self._walk(tx, org, connector, ids))))

    async def depth_below(self, tx: str, org: str, connector: str, ids: list, cap: int) -> int:
        self._in_tx(org, connector)
        return min(cap, len(self._walk(tx, org, connector, ids)))

    async def ancestors(self, tx: str, org: str, connector: str, ident: str, cap: int) -> list[LedgerRow]:
        self._in_tx(org, connector)
        rows = self._all(LEDGER, org, connector, tx)
        by_id, by_name = {r.id: r for r in rows}, {(r.entity, r.external_id): r for r in rows}
        above: list[LedgerRow] = []
        row = by_id.get(ident)
        while row is not None and len(above) < cap:
            row = by_name.get((row.entity, _place(row)[1]))
            above += [row] if row else []
        self.db.reads += len(above) - len(rows)
        return above

    async def delete_source_page(self, org: str, connector: str, limit: int) -> int:
        self._check(org, connector)
        removed = 0
        for table in (LEDGER, DETAILS, UPLOADS, SESSIONS):
            wide = None if table != LEDGER and self.fault == "removes_a_siblings_rows" else connector
            for key, row in list(self.db.tables[table].items()):
                if removed < limit and row.org_id == org and (wide is None or row.connector_id == wide):
                    del self.db.tables[table][key]
                    removed += 1
        return removed


def _place_pending(row: LedgerRow) -> bool:
    return (row.pending_container, row.pending_parent) != (None, None)


class _Harness(contract.Harness):
    async def rows_examined(self, _org: str, call: Callable[[], Awaitable[object]]) -> int:
        before = self.store.db.reads
        await call()
        return 0 if self.store.fault == "profile_counts_nothing" else self.store.db.reads - before


def _harness(fault: str = "") -> _Harness:
    db = _Db()
    provider = _Provider(db)
    return _Harness(provider, _Store(db, provider, fault), [])


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contract, "HELD_S", 0.01)


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_a_correct_store_passes(case) -> None:
    await case(_harness())


FAULTS = (
    "status_read_before_the_lock", "totals_read_before_the_lock", f"takes_over_{DETAILS}", f"takes_over_{UPLOADS}",
    f"takes_over_{SESSIONS}", "session_is_not_locked", "removes_a_siblings_rows", "profile_counts_nothing",
    "keeps_details", "deletes_any_upload", "due_has_no_next", "deletes_across_orgs",
)


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_faulty_store_is_caught(fault: str) -> None:
    for case in contract.CASES:
        harness = _harness(fault)
        try:
            async with asyncio.timeout(2):
                await case(harness)
        except (Exception, pytest.fail.Exception):
            return
        finally:
            for tx in list(harness.store.db.txs):
                with contextlib.suppress(KeyError, RuntimeError):
                    harness.store.db.end(tx, keep=False)
    pytest.fail(f"no case failed on a store that {fault}")
