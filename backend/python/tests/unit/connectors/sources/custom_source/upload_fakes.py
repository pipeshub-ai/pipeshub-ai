"""In-memory stand-ins for the upload rows, the ledger rows the clean-up reads, and the storage service."""

from __future__ import annotations

import copy
import hashlib
import itertools
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING

from app.connectors.sources.custom_source.content import Content
from app.connectors.sources.custom_source.contract import UploadEntry
from app.connectors.sources.custom_source.model import IngestContext, SourceState
from app.connectors.sources.custom_source.rules import internal_id
from app.connectors.sources.custom_source.upload_storage import (
    StorageBusy,
    StorageElsewhere,
    StorageRejected,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

NOW = 1_900_000_000_000
DAY = 86_400_000
MINUTE = 60_000
#: How long the storage service lets an attempt make a copy before another may take it over (its UPLOAD_LEASE_MS).
LEASE = 10 * MINUTE
_REQUESTS = itertools.count()


class Rows:
    def __init__(self) -> None:
        self.uploads: dict[tuple[str, str], object] = {}
        self.ledger: dict[tuple[str, str], object] = {}
        self.sources = {("o1", "s1"): "client", ("o1", "s2"): "client", ("o2", "s9"): "client"}
        self.status = ""
        self.totals_read: list[tuple] = []
        self.due: list = []  # ledger rows with something unsent

    async def touch_source(self, tx, org_id, connector_id, deltas) -> SourceState | None:
        client = self.sources.get((org_id, connector_id))
        if client is None:
            return None
        return SourceState(status=self.status, mode="push", paused=False, credentials=(client,))

    async def add_uploads(self, tx, org_id, rows) -> None:
        for row in rows:
            assert row.org_id == org_id
            self.uploads.setdefault((org_id, row.upload_id), row)

    def _own(self, org_id, connector_id, upload_id) -> object:
        assert org_id and connector_id
        row = self.uploads.get((org_id, upload_id))
        return row if row is not None and row.connector_id == connector_id else None

    async def read_uploads(self, tx, org_id, connector_id, upload_ids) -> dict:
        found = {u: self._own(org_id, connector_id, u) for u in upload_ids}
        return {u: r for u, r in found.items() if r is not None}

    async def delete_uploads(self, tx, org_id, connector_id, upload_ids) -> int:
        gone = [u for u in upload_ids if getattr(self._own(org_id, connector_id, u), "state", None) == "removing"]
        for upload_id in gone:
            del self.uploads[org_id, upload_id]
        return len(gone)

    async def move_upload(self, tx, org_id, connector_id, upload_id, expect, to, /, **fields) -> bool:
        row = self._own(org_id, connector_id, upload_id)
        if row is None or row.state != expect:
            return False
        self.uploads[org_id, upload_id] = replace(row, state=to, **fields)
        return True

    async def upload_totals(self, org_id, connector_id) -> tuple[int, int]:
        self.totals_read.append((org_id, connector_id))
        rows = [
            r for (org, _), r in self.uploads.items()
            if org == org_id and r.state not in ("kept", "removing") and connector_id in (None, r.connector_id)
        ]
        return len(rows), sum(r.size or 0 for r in rows)

    async def page_unfinished_uploads(self, org_id, updated_before_ms, limit) -> list:
        found = [
            r for (org, _), r in self.uploads.items()
            if org == org_id and r.state != "kept" and r.updated_at < updated_before_ms
        ]
        return sorted(found, key=lambda r: r.updated_at)[:limit]

    async def page_due(self, org_id, what, now_ms, after, limit, connector_id=None) -> SimpleNamespace:
        return SimpleNamespace(rows=[r for r in self.due if r.org_id == org_id], next=None)

    async def page_expired_sessions(self, org_id, now_ms, after, limit) -> SimpleNamespace:
        return SimpleNamespace(rows=(), next=None)

    async def page_expired(self, org_id, now_ms, after, limit) -> SimpleNamespace:
        found = sorted(
            (r for (org, _), r in self.ledger.items()
             if org == org_id and r.expires_at is not None and r.expires_at <= now_ms),
            key=lambda r: r.expires_at,
        )
        return SimpleNamespace(rows=tuple(found[:limit]), next=None)

    async def lock_rows(self, tx, org_id, connector_id, keys) -> dict:
        return {k.id: self.ledger[org_id, k.id] for k in keys if (org_id, k.id) in self.ledger}

    async def save_rows(self, tx, org_id, rows) -> None:
        for row in rows:
            self.ledger[org_id, row.id] = row

    async def delete_rows(self, tx, org_id, connector_id, ids) -> int:
        return sum(self.ledger.pop((org_id, i), None) is not None for i in ids)


class Graph:
    """The graph transactions: all or nothing over the rows."""

    def __init__(self, rows: Rows) -> None:
        self.rows = rows
        self.graph_provider = SimpleNamespace(
            is_write_conflict=lambda e: False, is_transient_error=lambda e, explicit=False: False,
        )
        self.nodes: dict[tuple[str, str], dict] = {}
        self.edges: list[tuple[str, str, str]] = []

    @asynccontextmanager
    async def transaction(self, *, explicit: bool | None = None) -> AsyncIterator[Tx]:
        before = copy.copy(self.rows.uploads), copy.copy(self.rows.ledger)
        try:
            yield Tx(self)
        except BaseException:
            self.rows.uploads, self.rows.ledger = before
            raise


class Tx:
    txn = "tx"

    def __init__(self, graph: Graph) -> None:
        self.graph = graph

    async def get_edges_from_node(self, node, edges, **_) -> list:
        return [e for e in self.graph.edges if e[0] == node and e[2] == edges]

    async def get_edges_to_node(self, node, edges, **_) -> list:
        return [e for e in self.graph.edges if e[1] == node and e[2] == edges]

    async def get_nodes_by_field_in(self, collection, field, values, *_, **__) -> list:
        return [self.graph.nodes[collection, v] for v in values if (collection, v) in self.graph.nodes]

    async def delete_nodes_and_edges(self, ids, collection) -> None:
        for node_id in ids:
            self.graph.nodes.pop((collection, node_id), None)

    async def delete_blocks_for_records(self, record_ids) -> None:
        pass


class Storage:
    """What the storage service keeps: the files sent, the checked copies and their claims."""

    def __init__(self, now_ms=lambda: NOW) -> None:
        self.now_ms = now_ms
        self.sent: dict[tuple, bytes] = {}
        self.copies: dict[tuple, str] = {}
        #: The copies still being made: whose attempt, and until when nobody else may make them.
        self.making: dict[tuple, tuple[object, int]] = {}
        self.busy: list[int | None] = []
        self.calls: list[str] = []
        self.signed: list[dict] = []
        self.limit = 1024 * 1024
        self.fail: str | None = None
        self.before_claim = None
        self.during_copy = None
        self.after_ready = None
        self.claims = 0
        self.refuse: dict[str, int] = {}
        self.stores = True
        self.elsewhere = False

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if self.busy:
            raise StorageBusy(self.busy.pop(0))

    async def upload_limit(self) -> int:
        return self.limit

    async def can_store(self, org_id) -> bool:
        return self.stores

    async def sign(self, org_id, **body) -> dict:
        self._call("sign")
        if body["uploadId"] in self.refuse:
            raise StorageRejected(self.refuse[body["uploadId"]])
        self.signed.append(body)
        key = (org_id, body["connectorId"], body["uploadId"])
        return {"url": key, "method": "PUT", "headers": {}}

    async def put(self, link, data) -> None:
        self._call("put")
        self.sent[link["url"]] = data
        self._after("put")

    async def finish(self, org_id, *, timeout, **body) -> dict:
        self._call("finish")
        if body["uploadId"] in self.refuse:
            raise StorageRejected(self.refuse[body["uploadId"]])
        key = (org_id, body["connectorId"], body["uploadId"])
        # Storage may already hold the object open when a delete arrives, before its claim.
        data = self.sent.get(key)
        if self.before_claim:
            hook, self.before_claim = self.before_claim, None
            await hook()
        claim = (*key, body["copyId"])
        attempt = object()
        if claim in self.copies and claim in self.making:
            if self.making[claim][1] > self.now_ms():
                raise StorageBusy(409)
            self.making[claim] = (attempt, self.now_ms() + LEASE)
        if claim not in self.copies:
            if data is None:
                return {"status": "not_found"}
            if len(data) != body["size"]:
                return {"status": "size_mismatch"}
            if hashlib.sha256(data).hexdigest() != body["sha256"]:
                return {"status": "hash_mismatch"}
            self.claims += 1
            self.copies[claim] = f"doc{self.claims}"
            self.making[claim] = (attempt, self.now_ms() + LEASE)
        document = self.copies[claim]
        await self._once("during_copy")
        if self.copies.get(claim) != document:
            # Its claim went while it copied: it removes what is at its copy's name.
            self.copies.pop(claim, None)
            return {"status": "not_found"}
        if claim in self.making:
            if self.making[claim][0] is not attempt:
                raise StorageBusy(409)
            del self.making[claim]
        await self._once("after_ready")
        self._after("finish")
        return {"status": "ready", "documentId": document}

    async def _once(self, name: str) -> None:
        hook = getattr(self, name)
        if hook:
            setattr(self, name, None)
            await hook()

    async def delete(self, org_id, **body) -> None:
        self._call("delete")
        if self.elsewhere:
            raise StorageElsewhere
        key = (org_id, body["connectorId"], body["uploadId"])
        if "copyId" in body:
            self.copies.pop((*key, body["copyId"]), None)
        else:
            self.sent.pop(key, None)

    def _after(self, step: str) -> None:
        if self.fail == step:
            self.fail = None
            raise Killed

    def files(self) -> int:
        return len(self.sent) + len(self.copies)


class Killed(BaseException):
    """The process dies here."""


class Config:
    async def get_config(self, key, *_, **__) -> dict:
        return {"scopedJwtSecret": "secret"}


class World:
    def __init__(self) -> None:
        self.now = NOW
        self.rows = Rows()
        self.graph = Graph(self.rows)
        self.storage = Storage(lambda: self.now)
        self.content = Content(self.graph, self.rows, self.storage, Config(), now_ms=lambda: self.now)

    def states(self) -> list[str]:
        return sorted(r.state for r in self.rows.uploads.values())


def context(org: str = "o1", source: str = "s1", client: str = "client") -> IngestContext:
    return IngestContext(org, source, "actor", client, f"request-{next(_REQUESTS)}")


def owner(external_id: str, org: str = "o1", source: str = "s1") -> str:
    return internal_id(org, source, "item", external_id)


def entry(external_id: str = "a", data: bytes = b"hello", name: str = "a.txt") -> UploadEntry:
    return UploadEntry(
        entity="item", id=external_id, fileName=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
    )
