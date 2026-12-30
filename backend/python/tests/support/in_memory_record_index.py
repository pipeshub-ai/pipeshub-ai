"""A `RecordIndex` in memory, with the conditional writes the Qdrant one makes: an insert of an absent document, an attribute replace, and a
scope-part write refused where the stored ``scopeFence`` is at or above the writer's, or where the document changed since a read. Reads evaluate the scope tree with
`scope_expr.evaluate`, the reference every store's translation is tested against. Attribute conditions are not supported (no test here
filters on attributes)."""

from __future__ import annotations

import copy
import uuid
from typing import TYPE_CHECKING, Any

from app.services.permissions.scope_fields import SCOPE_FENCE_FIELD
from app.services.vector_db import scope_expr as sx
from app.services.vector_db.record_index import (
    CONNECTOR_IDS_FIELD,
    ORG_FIELD,
    SCOPE_PART_KEYS,
    FacetCount,
    RecordIndex,
    RecordIndexCapabilities,
    RecordIndexDocument,
    RecordIndexQuery,
    TooManyMatches,
    WriteOutcome,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence


INSERT_ID = "insertId"


class InMemoryRecordIndex(RecordIndex):
    def __init__(self, *, made: bool = True) -> None:
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.made = made
        self.writes = 0
        #: awaited before every write request (a change that commits between a job's read and its write)
        self.before_write: Callable[[], Awaitable[None]] | None = None

    def capabilities(self) -> RecordIndexCapabilities:
        return RecordIndexCapabilities(exact_count=True)

    async def ensure_collection(self) -> None:
        self.made = True

    async def exists(self) -> bool:
        return self.made

    async def _hook(self) -> None:
        self.writes += 1
        if self.before_write is not None:
            await self.before_write()

    @staticmethod
    def _fresh(stored: Mapping[str, Any], fence: int | None) -> bool:
        return fence is None or int(stored.get(SCOPE_FENCE_FIELD) or 0) < fence

    async def upsert(self, documents: Sequence[RecordIndexDocument], *, fence: int) -> WriteOutcome:
        await self._hook()
        inserted, token = set(), uuid.uuid4().hex
        for d in documents:
            payload = d.to_payload()
            key = (d.org_id, d.record_id)
            held = self.docs.get(key)
            if held is None:
                self.docs[key] = {**payload, SCOPE_FENCE_FIELD: fence, INSERT_ID: token}
                inserted.add(d.record_id)
                continue
            held.update({k: v for k, v in payload.items() if k not in SCOPE_PART_KEYS})
        return WriteOutcome(completed=True, written=len(documents), status="completed", inserted=frozenset(inserted),
                            insert_id=token)

    async def write_scope(self, org_id: str, payloads: Mapping[str, Mapping[str, Any]], *, fence: int | None,
                          insert_id: str | None = None, unchanged: Mapping[str, Mapping[str, Any]] | None = None) -> WriteOutcome:
        await self._hook()
        for record_id, payload in payloads.items():
            held = self.docs.get((org_id, record_id))
            if held is None or not self._fresh(held, fence) or (insert_id is not None and held.get(INSERT_ID) != insert_id):
                continue
            if unchanged is not None and (record_id not in unchanged or any(
                    held.get(k) != unchanged[record_id].get(k) for k in (SCOPE_FENCE_FIELD, INSERT_ID))):
                continue
            held.update({k: copy.deepcopy(payload[k]) for k in SCOPE_PART_KEYS if k in payload})
            if fence is not None:
                held[SCOPE_FENCE_FIELD] = fence
        return WriteOutcome(completed=True, written=len(payloads), status="completed")

    async def read_scope(self, org_id: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        return {r: {k: copy.deepcopy(v) for k, v in held.items() if k in (*SCOPE_PART_KEYS, SCOPE_FENCE_FIELD, INSERT_ID)}
                for r in record_ids if (held := self.docs.get((org_id, r))) is not None}

    async def delete(self, org_id: str, record_ids: Sequence[str]) -> WriteOutcome:
        for r in record_ids:
            self.docs.pop((org_id, r), None)
        return WriteOutcome(completed=True, written=len(record_ids), status="completed")

    async def delete_org(self, org_id: str) -> WriteOutcome:
        for key in [k for k in self.docs if k[0] == org_id]:
            del self.docs[key]
        return WriteOutcome(completed=True, status="completed")

    async def count_org(self, org_id: str) -> int:
        return sum(1 for k in self.docs if k[0] == org_id)

    def _matches(self, query: RecordIndexQuery) -> list[str]:
        if query.where is not None:
            raise NotImplementedError("attribute conditions are not modelled here")
        tree = query.scope_tree()
        out = []
        for (org, record_id), payload in sorted(self.docs.items()):
            if org != query.org_id or payload.get(ORG_FIELD) != query.org_id:
                continue
            if query.connector_ids and not set(payload.get(CONNECTOR_IDS_FIELD) or []) & set(query.connector_ids):
                continue
            if sx.evaluate(tree, payload):
                out.append(record_id)
        return out

    async def count(self, query: RecordIndexQuery) -> int:
        return len(self._matches(query))

    async def facet(self, query: RecordIndexQuery, key: str, values: Sequence[str]) -> list[FacetCount]:
        raise NotImplementedError

    async def versions(self, org_id: str, record_ids: Sequence[str]) -> dict[str, int]:
        return {r: int(held["recordVersion"]) for r in record_ids if (held := self.docs.get((org_id, r))) is not None}

    async def unstamped_ids(self, org_id: str, connector_id: str, *, version: int, generation: int, limit: int) -> list[str]:
        return [r for (org, r), held in sorted(self.docs.items()) if org == org_id and connector_id in (held.get(CONNECTOR_IDS_FIELD) or [])
                and not (held.get("scopeFieldsVersion") == version and held.get("scopeGeneration") == generation)][:limit]

    async def record_ids(self, query: RecordIndexQuery, *, limit: int) -> list[str]:
        found = self._matches(query)
        if len(found) > limit:
            raise TooManyMatches(f"more than {limit} matches")
        return found
