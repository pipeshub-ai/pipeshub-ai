"""The record index on Qdrant (``app.services.vector_db.record_index``).

Configured from a measured run on one million records:

* a collection without vectors, one optimizer thread;
* payload indexes on disk;
* filter-aware HNSW links only on the access fields. Links on every attribute cost
  about 3 GiB per million records and a 7x slower build; with them only on access
  fields a million records fit in 4 GiB;
* ``orgId`` is a plain keyword index, as on the other collections: the org filter is
  index-backed whether one org or many share the collection.

Writes go through the REST API with ``wait=true`` and read the status as a string:
a server past the wait timeout answers 200 with ``wait_timeout`` while it keeps
applying the write, and the pinned client's enum would not parse that answer. Only
``completed`` counts as written.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING, Any

from qdrant_client.http.models import (  # type: ignore
    FieldCondition,
    Filter,
    MatchAny,
    MatchValue,
    Nested,
    NestedCondition,
    OptimizersConfigDiff,
    Range,
)

from app.services.permissions.scope_fields import (
    ACL_SCOPE_FIELD,
    PATH_IDS_FIELD,
    SCOPE_FENCE_FIELD,
    SCOPE_GENERATION_FIELD,
    SCOPE_STAMP_FIELD,
    SCOPE_VERSION_FIELD,
    checked_fence,
)
from app.services.vector_db import scope_expr as sx
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.qdrant.utils import QdrantUtils
from app.services.vector_db.record_index import (
    ATTR_DATE_FIELD,
    ATTR_KW_FIELD,
    ATTR_NUM_FIELD,
    CONNECTOR_NAME_FIELD,
    ELEMENT_KEY,
    ELEMENT_VALUE,
    ORG_FIELD,
    RECORD_ID_FIELD,
    RECORD_INDEX_COLLECTION,
    RECORD_INDEX_SCHEMA_VERSION,
    RECORD_TYPE_FIELD,
    RECORD_VERSION_FIELD,
    SCHEMA_VERSION_FIELD,
    SCOPE_PART_KEYS,
    AllOf,
    AnyOf,
    DateRange,
    FacetCount,
    IndexCondition,
    KeywordIn,
    NoneOf,
    NumberRange,
    RecordIndex,
    RecordIndexCapabilities,
    RecordIndexDocument,
    RecordIndexQuery,
    TooManyMatches,
    WriteOutcome,
    kw_term,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.services.vector_db.qdrant.qdrant import QdrantService

logger = logging.getLogger(__name__)

_POINT_NAMESPACE = uuid.UUID("6f1d3c52-6a0e-4a43-9a51-6b8f2c0e7d11")
#: Seconds a write waits for the server before it reports ``wait_timeout`` (the server's own default is 60).
WRITE_WAIT_SECONDS = 60
#: Exact per-value counts run at most this many at once (measured: 8 in parallel took 22-44 ms with zero error).
FACET_CONCURRENCY = 8
#: Server versions from which a payload index accepts ``enable_hnsw``; older servers build links on every field.
HNSW_FLAG_MIN_SERVER = (1, 20)
COMPLETED = "completed"

_KEYWORD, _INTEGER, _FLOAT = "keyword", "integer", "float"
#: (field, type, filter links in HNSW). Access fields keep their links; attributes do not.
PAYLOAD_INDEXES: tuple[tuple[str, str, bool], ...] = (
    (ORG_FIELD, _KEYWORD, True),
    (CONNECTOR_IDS_FIELD, _KEYWORD, True),
    (RECORD_GROUP_IDS_FIELD, _KEYWORD, True),
    (ROOT_RECORD_GROUP_IDS_FIELD, _KEYWORD, True),
    (SCOPE_STAMP_FIELD, _KEYWORD, True),
    (PATH_IDS_FIELD, _KEYWORD, True),
    (ACL_SCOPE_FIELD, _KEYWORD, True),
    (SCOPE_VERSION_FIELD, _INTEGER, True),
    (SCOPE_GENERATION_FIELD, _INTEGER, True),
    (SCHEMA_VERSION_FIELD, _INTEGER, False),
    (RECORD_ID_FIELD, _KEYWORD, False),
    (CONNECTOR_NAME_FIELD, _KEYWORD, False),
    (RECORD_TYPE_FIELD, _KEYWORD, False),
    (ATTR_KW_FIELD, _KEYWORD, False),
    (f"{ATTR_NUM_FIELD}[].{ELEMENT_KEY}", _KEYWORD, False),
    (f"{ATTR_NUM_FIELD}[].{ELEMENT_VALUE}", _FLOAT, False),
    (f"{ATTR_DATE_FIELD}[].{ELEMENT_KEY}", _KEYWORD, False),
    (f"{ATTR_DATE_FIELD}[].{ELEMENT_VALUE}", _INTEGER, False),
)


def point_id(org_id: str, record_id: str) -> str:
    return str(uuid.uuid5(_POINT_NAMESPACE, f"{org_id}:{record_id}"))


def index_schema(kind: str, *, hnsw: bool, hnsw_flag: bool) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": kind, "on_disk": True}
    if kind == _INTEGER:
        schema.update(lookup=True, range=True)
    if hnsw_flag:
        schema["enable_hnsw"] = hnsw
    return schema


def _parse_version(raw: str | None) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in (raw or "").lstrip("v").split(".")[:3]:
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def condition_to_qdrant(cond: IndexCondition) -> FieldCondition | Filter | NestedCondition:
    if isinstance(cond, KeywordIn):
        return FieldCondition(key=ATTR_KW_FIELD, match=MatchAny(any=[kw_term(cond.key, v) for v in cond.values]))
    if isinstance(cond, (NumberRange, DateRange)):
        array = ATTR_NUM_FIELD if isinstance(cond, NumberRange) else ATTR_DATE_FIELD
        return NestedCondition(nested=Nested(key=array, filter=Filter(must=[
            FieldCondition(key=ELEMENT_KEY, match=MatchValue(value=cond.key)),
            FieldCondition(key=ELEMENT_VALUE, range=Range(gte=cond.gte, lte=cond.lte)),
        ])))
    if isinstance(cond, AllOf):
        return Filter(must=[condition_to_qdrant(p) for p in cond.parts])
    if isinstance(cond, AnyOf):
        if not cond.parts:  # an empty should matches every point in Qdrant; any of nothing matches nothing
            return FieldCondition(key=ORG_FIELD, match=MatchAny(any=[]))
        return Filter(should=[condition_to_qdrant(p) for p in cond.parts])
    if isinstance(cond, NoneOf):
        return Filter(must_not=[condition_to_qdrant(p) for p in cond.parts])
    raise TypeError(f"not an index condition: {type(cond).__name__}")


def query_filter(query: RecordIndexQuery) -> Filter:
    sx.check_size(query.scope, "Qdrant")      # past a list's limit the query is refused (`ScopeFilterTooLarge`), never cut
    must: list[Any] = [
        FieldCondition(key=ORG_FIELD, match=MatchValue(value=query.org_id)),
        FieldCondition(key=SCHEMA_VERSION_FIELD, match=MatchValue(value=RECORD_INDEX_SCHEMA_VERSION)),
        QdrantUtils.scope_node(query.scope_tree()),
    ]
    if query.connector_ids:
        must.append(FieldCondition(key=CONNECTOR_IDS_FIELD, match=MatchAny(any=list(query.connector_ids))))
    if query.where is not None:
        must.append(condition_to_qdrant(query.where))
    return Filter(must=must)


#: A token each `upsert` call stores with the documents it inserts, to tell its own inserts from another writer's on the read back. The
#: fence cannot: two writers can take the same microsecond.
INSERT_ID_FIELD = "insertId"


def _attributes(document: RecordIndexDocument) -> dict[str, Any]:
    """The operation that writes a document's attribute part and leaves its scope part (the scope jobs') as it is."""
    attributes = {k: v for k, v in document.to_payload().items() if k not in SCOPE_PART_KEYS}
    return {"set_payload": {"payload": attributes, "points": [point_id(document.org_id, document.record_id)]}}


class QdrantRecordIndex(RecordIndex):
    def __init__(self, service: QdrantService, collection: str = RECORD_INDEX_COLLECTION) -> None:
        self._service = service
        self._collection = collection
        self._hnsw_flag: bool | None = None

    def capabilities(self) -> RecordIndexCapabilities:
        # substring needs a phrase or substring index this collection does not build; not claimed
        return RecordIndexCapabilities(exact_count=True, facets=True, nested_range=True, substring=False)

    @property
    def _client(self) -> Any:  # noqa: ANN401
        return self._service.get_service_client()

    async def _request(self, method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = await self._client.http.client.request(type_=dict, method=method, url=url, json=body)
        return response or {}

    async def _supports_hnsw_flag(self) -> bool:
        """From the server's own version: the client is pinned, the server may be older."""
        if self._hnsw_flag is None:
            # None (unreadable) parses below every minimum, so an unknown server gets the schema every version accepts
            self._hnsw_flag = _parse_version(await self._service.server_version()) >= HNSW_FLAG_MIN_SERVER
        return self._hnsw_flag

    async def ensure_collection(self) -> None:
        if not await self._service.collection_exists(self._collection):
            await self._client.create_collection(
                collection_name=self._collection, vectors_config={},
                optimizers_config=OptimizersConfigDiff(max_optimization_threads=1),
                on_disk_payload=True,
            )
            logger.debug("record index: created collection %s", self._collection)
        hnsw_flag = await self._supports_hnsw_flag()
        for name, kind, hnsw in PAYLOAD_INDEXES:
            await self._request("PUT", f"/collections/{self._collection}/index?wait=true", {
                "field_name": name,
                "field_schema": index_schema(kind, hnsw=hnsw, hnsw_flag=hnsw_flag),
            })
        logger.debug("record index: %d payload indexes ensured on %s (hnsw flag %s)",
                     len(PAYLOAD_INDEXES), self._collection, hnsw_flag)

    @staticmethod
    def _outcome(response: dict[str, Any], written: int) -> WriteOutcome:
        status = str((response.get("result") or {}).get("status") or "")
        return WriteOutcome(completed=status == COMPLETED, written=written if status == COMPLETED else 0, status=status)

    @staticmethod
    def _batch_outcome(response: dict[str, Any], written: int) -> WriteOutcome:
        statuses = [str((r or {}).get("status") or "") for r in (response.get("result") or [])]
        done = bool(statuses) and all(s == COMPLETED for s in statuses)
        return WriteOutcome(completed=done, written=written if done else 0, status=COMPLETED if done else ",".join(sorted(set(statuses))))

    async def _batch(self, operations: list[dict[str, Any]], written: int, what: str) -> WriteOutcome:
        response = await self._request(
            "POST", f"/collections/{self._collection}/points/batch?wait=true&timeout={WRITE_WAIT_SECONDS}", {"operations": operations},
        )
        outcome = self._batch_outcome(response, written)
        if not outcome.completed:
            logger.warning("record_index.write_incomplete", extra={"operation": what, "count": written, "status": outcome.status})
        return outcome

    @staticmethod
    def _selector(org_id: str, pid: str, fence: int | None, insert_id: str | None = None,
                  seen: Mapping[str, Any] | None = None) -> dict[str, Any]:
        selector: dict[str, Any] = {"must": [{"key": ORG_FIELD, "match": {"value": org_id}}, {"has_id": [pid]}]}
        if insert_id is not None:
            selector["must"].append({"key": INSERT_ID_FIELD, "match": {"value": insert_id}})
        if seen is not None:      # the document as a read left it: a write or an insert since changed one of these
            for key in (SCOPE_FENCE_FIELD, INSERT_ID_FIELD):
                value = seen.get(key)
                selector["must"].append({"is_empty": {"key": key}} if value is None else {"key": key, "match": {"value": value}})
        if fence is not None:      # a stored fence at or above this one was written from a later graph read
            selector["must_not"] = [{"key": SCOPE_FENCE_FIELD, "range": {"gte": fence}}]
        return selector

    async def exists(self) -> bool:
        return bool(await self._service.collection_exists(self._collection))

    async def upsert(self, documents: Sequence[RecordIndexDocument], *, fence: int) -> WriteOutcome:
        if not documents:
            return WriteOutcome(completed=True)
        checked_fence(fence)
        # Documents already there take their attributes by id, one operation each; new ones are inserted in one operation (twenty times
        # cheaper per document). insert_only keeps a document inserted since the probe as its writer left it.
        held = {str(p.id) for p in await self._client.retrieve(
            collection_name=self._collection, ids=[point_id(d.org_id, d.record_id) for d in documents], with_payload=False, with_vectors=False)}
        fresh = [d for d in documents if point_id(d.org_id, d.record_id) not in held]
        token = uuid.uuid4().hex
        operations: list[dict[str, Any]] = [{"upsert": {"update_mode": "insert_only", "points": [
            {"id": point_id(d.org_id, d.record_id), "vector": {}, "payload": {**d.to_payload(), SCOPE_FENCE_FIELD: fence, INSERT_ID_FIELD: token}}
            for d in fresh]}}] if fresh else []
        operations += [_attributes(d) for d in documents if point_id(d.org_id, d.record_id) in held]
        outcome = await self._batch(operations, len(documents), "upsert")
        if not outcome.completed or not fresh:
            return outcome
        # A writer that also found a document absent may have inserted it first, and insert_only then kept that one whole: one read
        # finds those (another token stored), and they take this write's attributes. A document deleted since is left deleted.
        stored = {str(p.id): (p.payload or {}).get(INSERT_ID_FIELD) for p in await self._client.retrieve(
            collection_name=self._collection, ids=[point_id(d.org_id, d.record_id) for d in fresh], with_payload=[INSERT_ID_FIELD],
            with_vectors=False)}
        lost = [d for d in fresh if (pid := point_id(d.org_id, d.record_id)) in stored and stored[pid] != token]
        inserted = frozenset(d.record_id for d in fresh if stored.get(point_id(d.org_id, d.record_id)) == token)
        outcome = WriteOutcome(completed=True, written=outcome.written, status=outcome.status, inserted=inserted, insert_id=token)
        if not lost:
            return outcome
        logger.debug("record_index.insert_lost", extra={"count": len(lost)})
        retried = await self._batch([_attributes(d) for d in lost], len(lost), "upsert_attributes")
        return outcome if retried.completed else WriteOutcome(completed=False, status=retried.status)

    async def write_scope(self, org_id: str, payloads: Mapping[str, Mapping[str, Any]], *, fence: int | None,
                          insert_id: str | None = None, unchanged: Mapping[str, Mapping[str, Any]] | None = None) -> WriteOutcome:
        if not payloads:
            return WriteOutcome(completed=True)
        if not org_id:
            raise ValueError("write_scope needs an org_id")
        if fence is not None:
            checked_fence(fence)
        operations = []
        for record_id, payload in payloads.items():
            scope = {k: payload[k] for k in SCOPE_PART_KEYS if k in payload}
            if fence is not None:
                scope[SCOPE_FENCE_FIELD] = fence
            if unchanged is not None and record_id not in unchanged:
                continue
            selector = self._selector(org_id, point_id(org_id, record_id), fence, insert_id,
                                      None if unchanged is None else unchanged[record_id])
            operations.append({"set_payload": {"payload": scope, "filter": selector}})
        return await self._batch(operations, len(payloads), "write_scope")

    async def read_scope(self, org_id: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not record_ids:
            return {}
        points = await self._client.retrieve(
            collection_name=self._collection, ids=[point_id(org_id, r) for r in record_ids],
            with_payload=[ORG_FIELD, RECORD_ID_FIELD, SCOPE_FENCE_FIELD, INSERT_ID_FIELD, *SCOPE_PART_KEYS], with_vectors=False,
        )
        out: dict[str, dict[str, Any]] = {}
        for p in points:
            payload = dict(p.payload or {})
            if payload.get(ORG_FIELD) == org_id and payload.get(RECORD_ID_FIELD) is not None:
                out[str(payload[RECORD_ID_FIELD])] = payload
        return out

    async def unstamped_ids(self, org_id: str, connector_id: str, *, version: int, generation: int, limit: int) -> list[str]:
        if not await self.exists():
            return []
        flt = Filter(must=[FieldCondition(key=ORG_FIELD, match=MatchValue(value=org_id)),
                           FieldCondition(key=CONNECTOR_IDS_FIELD, match=MatchValue(value=connector_id))],
                     must_not=[Filter(must=[FieldCondition(key=SCOPE_VERSION_FIELD, match=MatchValue(value=version)),
                                            FieldCondition(key=SCOPE_GENERATION_FIELD, match=MatchValue(value=generation))])])
        points, _ = await self._client.scroll(collection_name=self._collection, scroll_filter=flt, limit=limit,
                                              with_payload=[RECORD_ID_FIELD], with_vectors=False)
        return [str((p.payload or {}).get(RECORD_ID_FIELD)) for p in points]

    async def record_ids(self, query: RecordIndexQuery, *, limit: int) -> list[str]:
        flt, out, offset = query_filter(query), list[str](), None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self._collection, scroll_filter=flt, limit=min(1000, limit + 1), offset=offset,
                with_payload=[RECORD_ID_FIELD], with_vectors=False,
            )
            out.extend(str((p.payload or {}).get(RECORD_ID_FIELD)) for p in points)
            if len(out) > limit:
                raise TooManyMatches(f"more than {limit} matches")
            if offset is None:
                return out

    async def delete(self, org_id: str, record_ids: Sequence[str]) -> WriteOutcome:
        if not record_ids:
            return WriteOutcome(completed=True)
        response = await self._request(
            "POST", f"/collections/{self._collection}/points/delete?wait=true&timeout={WRITE_WAIT_SECONDS}",
            {"points": [point_id(org_id, r) for r in record_ids]},
        )
        return self._outcome(response, len(record_ids))

    async def delete_org(self, org_id: str) -> WriteOutcome:
        if not org_id:
            raise ValueError("delete_org needs an org_id")
        if not await self._service.collection_exists(self._collection):
            return WriteOutcome(completed=True, status=COMPLETED)
        response = await self._request(
            "POST", f"/collections/{self._collection}/points/delete?wait=true&timeout={WRITE_WAIT_SECONDS}",
            {"filter": {"must": [{"key": ORG_FIELD, "match": {"value": org_id}}]}},
        )
        return self._outcome(response, 0)

    async def count_org(self, org_id: str) -> int:
        if not org_id:
            raise ValueError("count_org needs an org_id")
        if not await self._service.collection_exists(self._collection):
            return 0
        result = await self._client.count(
            collection_name=self._collection, exact=True,
            count_filter=Filter(must=[FieldCondition(key=ORG_FIELD, match=MatchValue(value=org_id))]),
        )
        return int(result.count)

    async def count(self, query: RecordIndexQuery) -> int:
        result = await self._client.count(collection_name=self._collection, count_filter=query_filter(query), exact=True)
        return int(result.count)

    async def facet(self, query: RecordIndexQuery, key: str, values: Sequence[str]) -> list[FacetCount]:
        gate = asyncio.Semaphore(FACET_CONCURRENCY)

        async def one(value: str) -> FacetCount:
            narrowed = AllOf((query.where, KeywordIn(key, (value,)))) if query.where is not None else KeywordIn(key, (value,))
            async with gate:
                n = await self.count(RecordIndexQuery(query.org_id, query.scope, narrowed, query.connector_ids, query.arm))
            return FacetCount(value, n)

        return list(await asyncio.gather(*(one(v) for v in dict.fromkeys(values))))

    async def versions(self, org_id: str, record_ids: Sequence[str]) -> dict[str, int]:
        if not record_ids:
            return {}
        points = await self._client.retrieve(
            collection_name=self._collection, ids=[point_id(org_id, r) for r in record_ids],
            with_payload=[RECORD_ID_FIELD, RECORD_VERSION_FIELD, ORG_FIELD], with_vectors=False,
        )
        out: dict[str, int] = {}
        for p in points:
            payload = p.payload or {}
            if payload.get(ORG_FIELD) == org_id and isinstance(payload.get(RECORD_VERSION_FIELD), int):
                out[str(payload[RECORD_ID_FIELD])] = int(payload[RECORD_VERSION_FIELD])
        return out
