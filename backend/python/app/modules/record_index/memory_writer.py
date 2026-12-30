"""The reference writer of document v2: the fenced-write contract (``IndexWriterV2``) in memory.

The projector's tests run against it, and the conformance cases every store's writer passes were written against it
first, so a store that answers differently from this one is the one to fix.
"""

from __future__ import annotations

import copy
import time
from typing import TYPE_CHECKING, Any

from app.services.vector_db.record_index import (
    ATTRIBUTE_PART_FIELDS,
    DELETED_AT_FIELD,
    DOC_HASH_FIELD,
    FENCE_FIELD,
    MAX_FENCE,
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

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence


class InMemoryIndexWriter(IndexWriterV2):
    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._docs: dict[tuple[str, str], dict[str, Any]] = {}
        self._monotonic = monotonic
        #: A test's hold inside a call, after its reads and before its writes land.
        self.pause: Callable[[], Awaitable[None]] | None = None

    def capabilities(self) -> WriterCapabilities:
        return WriterCapabilities(serves_readers=False, conditional_upsert=True, write_deadline_s=self.write_deadline_s)

    async def ensure_collection(self) -> StartupCheck:
        return StartupCheck(ok=True)

    async def upsert_attributes_fenced(self, docs: Sequence[IndexDocumentV2], *, insert_scope: InsertScope,
                                       repair: bool = False) -> FencedWriteOutcome:
        out = FencedWriteOutcome()
        started = self._monotonic()
        docs = latest_per_record(docs)
        absent = [d for d in docs if self._inserts(d)]
        scopes: dict[str, Mapping[str, Any]] = {}
        by_connector: dict[tuple[str, str], list[str]] = {}
        for d in absent:
            by_connector.setdefault((d.org_id, d.connector_id), []).append(d.record_id)
        for (org_id, connector_id), ids in by_connector.items():
            scopes.update({f"{org_id}\x00{rid}": part
                           for rid, part in (await insert_scope(org_id, connector_id, ids)).items()})
        if self.pause is not None:
            await self.pause()
        if self._monotonic() - started > self.write_deadline_s:
            out.unproven.update(d.record_id for d in docs)
            return out
        for d in docs:
            stored = self._docs.get((d.org_id, d.record_id))
            if stored is None or self._inserts(d):
                scope = scopes.get(f"{d.org_id}\x00{d.record_id}")
                if scope is None:
                    out.unproven.add(d.record_id)
                    continue
                self._docs[(d.org_id, d.record_id)] = {**copy.deepcopy(dict(scope)), **d.identity(),
                                                       **copy.deepcopy(dict(d.attributes))}
                out.written.add(d.record_id)
                out.inserted.add(d.record_id)
                continue
            held = int(stored[FENCE_FIELD])
            if held < d.fence or (held == d.fence and repair and stored[DOC_HASH_FIELD] != d.doc_hash):
                stored.update(copy.deepcopy(dict(d.attributes)))
                out.written.add(d.record_id)
            else:
                out.superseded.add(d.record_id)
        return out

    def _inserts(self, d: IndexDocumentV2) -> bool:
        """No document, or one of another connector that this write takes over (see ``IndexWriterV2``)."""
        stored = self._docs.get((d.org_id, d.record_id))
        return stored is None or (stored.get("connectorId") != d.connector_id
                                  and int(stored[FENCE_FIELD]) != MAX_FENCE and int(stored[FENCE_FIELD]) <= d.fence)

    async def delete_fenced(self, org_id: str, connector_id: str, record_ids: Sequence[str], *,
                            deleted_at_ms: int) -> FencedWriteOutcome:
        out = FencedWriteOutcome()
        part = empty_attribute_part() | {FENCE_FIELD: MAX_FENCE, DOC_HASH_FIELD: "", TOMBSTONE_FIELD: True,
                                         DELETED_AT_FIELD: deleted_at_ms}
        for rid in dict.fromkeys(record_ids):
            stored = self._docs.get((org_id, rid))
            if stored is not None and stored[FENCE_FIELD] == MAX_FENCE:
                out.superseded.add(rid)
                continue
            if stored is None:
                stored = self._docs[(org_id, rid)] = {"orgId": org_id, "recordId": rid, "connectorId": connector_id}
            stored.update(part)
            out.written.add(rid)
        return out

    async def purge(self, org_id: str, connector_id: str | None) -> int:
        gone = [k for k, d in self._docs.items()
                if k[0] == org_id and (connector_id is None or d.get("connectorId") == connector_id)]
        for key in gone:
            del self._docs[key]
        return len(gone)

    async def collect_tombstones(self, org_id: str, connector_id: str, *, deleted_before_ms: int, limit: int) -> int:
        gone = [k for k, d in sorted(self._docs.items())
                if k[0] == org_id and d.get("connectorId") == connector_id and d[FENCE_FIELD] == MAX_FENCE
                and int(d.get(DELETED_AT_FIELD) or 0) < deleted_before_ms][:limit]
        for key in gone:
            del self._docs[key]
        return len(gone)

    async def read(self, org_id: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        return {rid: copy.deepcopy(d) for rid in record_ids if (d := self._docs.get((org_id, rid))) is not None}

    async def versions(self, org_id: str, connector_id: str | None, *, after: str | None, limit: int) -> list[VersionRow]:
        rows = sorted(((rid, d) for (org, rid), d in self._docs.items()
                       if org == org_id and (connector_id is None or d.get("connectorId") == connector_id)
                       and (after is None or rid > after)), key=lambda row: row[0])
        return [VersionRow(rid, int(d[FENCE_FIELD]), str(d[DOC_HASH_FIELD] or ""), bool(d[TOMBSTONE_FIELD]),
                           str(d.get("connectorId") or "")) for rid, d in rows[:limit]]

    async def holds_any(self, org_id: str, connector_id: str | None) -> bool:
        return any(org == org_id and (connector_id is None or d.get("connectorId") == connector_id)
                   for (org, _), d in self._docs.items())

    def write_scope(self, org_id: str, record_ids: Sequence[str], payload: Mapping[str, Any]) -> None:
        """A scope writer's write: scope fields of existing documents only."""
        if set(payload) & set(ATTRIBUTE_PART_FIELDS):
            raise ValueError("a scope write names no attribute field")
        for rid in record_ids:
            if (stored := self._docs.get((org_id, rid))) is not None:
                stored.update(copy.deepcopy(dict(payload)))
