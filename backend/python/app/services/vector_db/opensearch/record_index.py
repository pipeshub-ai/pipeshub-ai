"""The record index on OpenSearch: document v2's fenced writer (``app.services.vector_db.record_index.IndexWriterV2``).

One index, ``record_index_v2``, one shard (a ``terms`` aggregation was inexact even on one shard at a million
documents, so readers use composite aggregations only; more shards wait until those are measured exact across shards).
Keyword arrays (``attr_kw``, ``attr_present`` and the other key lists) are indexed, typed values are stored with the
document without being indexed, and the scope fields are mapped as the vector indexes map them. Unknown fields are kept in ``_source`` and not indexed, so
a field a newer release adds survives an older writer.

An attribute write is a scripted ``update``: the script replaces the closed attribute field set when the stored fence is
lower (or, with repair, equal with another hash) and is a no-op otherwise, so the store refuses a stale write itself.
A document absent when the page was read is sent with an ``upsert`` body carrying its scope part, which OpenSearch
inserts only while the document is still absent; one written in between gets the script instead. Each write carries
``fence``, so the script never meets a document without one. The document id is ``<org>:<record>``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opensearchpy.exceptions import NotFoundError, RequestError  # type: ignore

from app.services.permissions.scope_fields import (
    SCOPE_FENCE_FIELD,
)
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
    SCOPE_INTEGER_INDEXES,
    SCOPE_KEYWORD_INDEXES,
)
from app.services.vector_db.record_index import (
    ATTRIBUTE_PART_FIELDS,
    DELETED_AT_FIELD,
    DOC_HASH_FIELD,
    FENCE_FIELD,
    MAX_FENCE,
    ORG_FIELD,
    RECORD_ID_FIELD,
    RECORD_INDEX_V2_COLLECTION,
    TOMBSTONE_FIELD,
    FencedWriteOutcome,
    IndexDocumentV2,
    IndexWriterV2,
    InsertScope,
    StartupCheck,
    VersionRow,
    WriterCapabilities,
    empty_attribute_part,
)
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from opensearchpy import AsyncOpenSearch  # type: ignore

logger = create_logger("opensearch_record_index")

INDEX = RECORD_INDEX_V2_COLLECTION
CONNECTOR_FIELD = "connectorId"
SCOPE_TOKEN_FIELD = "scopeToken"
#: Records per bulk request. A feed page is 100; a full-pass page may be larger and is split.
OS_WRITE_BATCH = 500
#: How often one update re-reads a document another writer changed under it before it gives up (then: unproven).
OS_RETRY_ON_CONFLICT = 5
#: Delete-by-query passes of a purge or a tombstone collection while documents keep changing under it.
OS_PURGE_PASSES = 3

_KEYWORD = {"type": "keyword"}
_LONG = {"type": "long"}
_KEYWORD_LISTS = ("attr_kw", "attr_present", "attr_unknown", "attr_draft", "attr_extracted", "attr_corrected", "ctx_kw", "conv_kw")
MAPPING: dict[str, Any] = {
    "dynamic": False,
    "properties": {
        ORG_FIELD: _KEYWORD, RECORD_ID_FIELD: _KEYWORD, CONNECTOR_FIELD: _KEYWORD,
        FENCE_FIELD: _LONG, "attrRev": _LONG, "projEpoch": _LONG, "schemaVersion": {"type": "integer"}, "slotGen": _LONG,
        DOC_HASH_FIELD: _KEYWORD, "recordType": _KEYWORD, "recordGroupId": _KEYWORD,
        **dict.fromkeys(_KEYWORD_LISTS, _KEYWORD),
        # Typed values ride in the document for reconcile and rebuilds; ranges, sorts and sums read slot fields, which
        # are mapped when a key is given a slot.
        "attr_num": {"type": "object", "enabled": False}, "attr_date": {"type": "object", "enabled": False},
        "virtualRecordId": _KEYWORD, "textIndexed": {"type": "boolean"},
        TOMBSTONE_FIELD: {"type": "boolean"}, DELETED_AT_FIELD: _LONG,
        SCOPE_FENCE_FIELD: _LONG, SCOPE_TOKEN_FIELD: _KEYWORD,
        CONNECTOR_IDS_FIELD: _KEYWORD, RECORD_GROUP_IDS_FIELD: _KEYWORD, ROOT_RECORD_GROUP_IDS_FIELD: _KEYWORD,
        **dict(SCOPE_KEYWORD_INDEXES), **dict(SCOPE_INTEGER_INDEXES),
    },
}
SETTINGS: dict[str, Any] = {"index": {"number_of_shards": 1}}

# Fences reach 2**63 - 1, so they are compared as longs whatever width the JSON number was parsed at.
_SCRIPT = """
long stored = ctx._source.fence == null ? -1L : ((Number) ctx._source.fence).longValue();
long f = ((Number) params.f).longValue();
if (stored < f || (stored == f && params.repair && !Objects.equals(ctx._source.doc_hash, params.h))) {
  for (entry in params.a.entrySet()) { ctx._source[entry.getKey()] = entry.getValue(); }
} else {
  ctx.op = 'none';
}
"""


class RecordIndexWriteError(RuntimeError):
    """The store answered a write with an error that is not a refusal or a missing document."""


class PurgeNotFinished(RecordIndexWriteError):
    """A purge or a tombstone collection left documents it should have removed: the caller runs it again."""


class RecordIndexReadError(RuntimeError):
    """The store could not answer for a document: an outage, not an absence."""


def doc_id(org_id: str, record_id: str) -> str:
    return f"{org_id}:{record_id}"


def _latest(docs: Iterable[IndexDocumentV2]) -> list[IndexDocumentV2]:
    best: dict[tuple[str, str], IndexDocumentV2] = {}
    for d in docs:
        key = (d.org_id, d.record_id)
        if (seen := best.get(key)) is None or d.fence > seen.fence:
            best[key] = d
    return [best[k] for k in sorted(best)]


def tombstone(org_id: str, connector_id: str, record_id: str, deleted_at_ms: int) -> IndexDocumentV2:
    attributes = empty_attribute_part()
    attributes.update({FENCE_FIELD: MAX_FENCE, DOC_HASH_FIELD: "", TOMBSTONE_FIELD: True, DELETED_AT_FIELD: int(deleted_at_ms)})
    return IndexDocumentV2(org_id, record_id, connector_id, attributes)


async def _no_scope(org_id: str, connector_id: str, record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]:
    """A tombstone written where no document was carries no scope part: nothing reads or stamps it."""
    return {rid: {} for rid in record_ids}


def _update(d: IndexDocumentV2, scope: Mapping[str, Any] | None, *, repair: bool) -> list[dict[str, Any]]:
    attributes = {name: d.attributes[name] for name in ATTRIBUTE_PART_FIELDS}
    body: dict[str, Any] = {"script": {"lang": "painless", "source": _SCRIPT,
                                       "params": {"f": d.fence, "h": d.doc_hash, "repair": repair, "a": attributes}}}
    if scope is not None:
        body["upsert"] = {**scope, **d.identity(), **attributes}
    return [{"update": {"_index": INDEX, "_id": doc_id(d.org_id, d.record_id), "retry_on_conflict": OS_RETRY_ON_CONFLICT}}, body]


def _org_query(org_id: str, connector_id: str | None, *extra: dict[str, Any]) -> dict[str, Any]:
    terms = [{"term": {ORG_FIELD: org_id}}]
    if connector_id is not None:
        terms.append({"term": {CONNECTOR_FIELD: connector_id}})
    return {"bool": {"filter": [*terms, *extra]}}


class OpenSearchRecordIndexWriter(IndexWriterV2):
    """Document v2 on OpenSearch. ``client`` returns the running loop's client (the provider keeps one per loop)."""

    def __init__(self, client: Callable[[], AsyncOpenSearch]) -> None:
        self._client = client

    def capabilities(self) -> WriterCapabilities:
        return WriterCapabilities(serves_readers=False, conditional_upsert=True)

    async def ensure_collection(self) -> StartupCheck:
        client = self._client()
        try:
            await client.indices.create(index=INDEX, body={"settings": SETTINGS, "mappings": MAPPING})
        except RequestError as e:
            if getattr(e, "error", "") != "resource_already_exists_exception":
                raise
        got = await client.indices.get_mapping(index=INDEX)
        props = next(iter(got.values()), {}).get("mappings", {}).get("properties", {})
        if (props.get(FENCE_FIELD) or {}).get("type") != "long" or (props.get(ORG_FIELD) or {}).get("type") != "keyword":
            # Another writer made an index of this name with dynamic mappings: a fence compared as text is no fence.
            logger.warning("record_index.v2.unsupported", extra={"store": "opensearch", "reason": "mapping"})
            return StartupCheck(ok=False, reason="mapping")
        return StartupCheck(ok=True)

    async def upsert_attributes_fenced(self, docs: Sequence[IndexDocumentV2], *, insert_scope: InsertScope,
                                       repair: bool = False) -> FencedWriteOutcome:
        outcome = FencedWriteOutcome()
        latest = _latest(docs)
        for i in range(0, len(latest), OS_WRITE_BATCH):
            await self._write(latest[i:i + OS_WRITE_BATCH], insert_scope, outcome, repair=repair)
        return outcome

    async def delete_fenced(self, org_id: str, connector_id: str, record_ids: Sequence[str], *,
                            deleted_at_ms: int) -> FencedWriteOutcome:
        docs = [tombstone(org_id, connector_id, rid, deleted_at_ms) for rid in dict.fromkeys(record_ids)]
        return await self.upsert_attributes_fenced(docs, insert_scope=_no_scope)

    async def _write(self, docs: list[IndexDocumentV2], insert_scope: InsertScope, outcome: FencedWriteOutcome, *,
                     repair: bool) -> None:
        client = self._client()
        ids = [doc_id(d.org_id, d.record_id) for d in docs]
        got = await client.mget(index=INDEX, body={"ids": ids}, _source=False, realtime=True)
        held = {d["_id"] for d in got.get("docs", ()) if d.get("found")}
        absent: dict[tuple[str, str], list[str]] = {}
        for d in docs:
            if doc_id(d.org_id, d.record_id) not in held:
                absent.setdefault((d.org_id, d.connector_id), []).append(d.record_id)
        scopes: dict[tuple[str, str], Mapping[str, Any]] = {}
        for (org_id, connector_id), rids in absent.items():
            answer = await insert_scope(org_id, connector_id, rids)
            scopes.update({(org_id, rid): answer[rid] for rid in rids if rid in answer})
        actions: list[dict[str, Any]] = []
        sent: list[IndexDocumentV2] = []
        for d in docs:
            key = (d.org_id, d.record_id)
            if doc_id(*key) in held or key in scopes:
                actions += _update(d, scopes.get(key), repair=repair)
                sent.append(d)
            else:
                # Absent, and its scope answer left it out: it cannot be inserted without a scope part.
                outcome.unproven.add(d.record_id)
        if not actions:
            return
        response = await client.bulk(body=actions, refresh=False)
        counts = {"written": 0, "inserted": 0, "superseded": 0, "unproven": 0}
        for d, item in zip(sent, response.get("items", ()), strict=True):
            result = item.get("update", {})
            status = int(result.get("status", 0))
            if result.get("result") == "created":
                outcome.written.add(d.record_id)
                outcome.inserted.add(d.record_id)
                counts["inserted"] += 1
            elif result.get("result") == "updated":
                outcome.written.add(d.record_id)
            elif result.get("result") == "noop":
                outcome.superseded.add(d.record_id)
                counts["superseded"] += 1
            elif status in (404, 409, 429):
                # Gone since the page was read (a purge), still contended after the retries, or the store shed the
                # write: nothing proves it either way.
                outcome.unproven.add(d.record_id)
                counts["unproven"] += 1
            else:
                raise RecordIndexWriteError(f"record index write failed with status {status}")
        counts["written"] = sum(1 for d in sent if d.record_id in outcome.written)
        logger.debug("record_index.v2.write", extra={"store": "opensearch", "documents": len(docs), **counts})

    async def _refresh(self) -> None:
        await self._client().indices.refresh(index=INDEX)

    async def purge(self, org_id: str, connector_id: str | None) -> int:
        # The projector purges a second time later for writes that were in flight in another process.
        return await self._delete_matching(_org_query(org_id, connector_id), limit=None, org_id=org_id)

    async def collect_tombstones(self, org_id: str, connector_id: str, *, deleted_before_ms: int, limit: int) -> int:
        query = _org_query(org_id, connector_id, {"term": {TOMBSTONE_FIELD: True}}, {"term": {FENCE_FIELD: MAX_FENCE}},
                           {"range": {DELETED_AT_FIELD: {"lt": int(deleted_before_ms)}}})
        return await self._delete_matching(query, limit=int(limit), org_id=org_id)

    async def _delete_matching(self, query: dict[str, Any], *, limit: int | None, org_id: str) -> int:
        """Delete what ``query`` matches; raise ``PurgeNotFinished`` unless the store says nothing was left behind.

        A delete by query skips a document written after its snapshot (a version conflict) and reports shard or bulk
        failures in a successful answer: either leaves matching documents in place, so a count alone would report a
        partial purge as complete. Conflicts get another pass; failures, a timeout or conflicts on every pass raise."""
        removed = 0
        for attempt in range(1, OS_PURGE_PASSES + 1):
            # The index exists only once the projector ran, and org erase calls this whether or not it did: an index
            # never created (or dropped) holds nothing to delete.
            try:
                # It sees what the last refresh made searchable: refresh first, or documents written just before would stay.
                await self._refresh()
                extra = {} if limit is None else {"max_docs": limit - removed}
                done = await self._client().delete_by_query(index=INDEX, body={"query": query}, refresh=True,
                                                            conflicts="proceed", wait_for_completion=True, **extra)
            except NotFoundError:
                return removed
            removed += int(done.get("deleted", 0))
            conflicts = int(done.get("version_conflicts", 0))
            if done.get("failures") or done.get("timed_out"):
                raise PurgeNotFinished(f"delete by query reported {len(done.get('failures') or ())} failures")
            if conflicts == 0 or (limit is not None and removed >= limit):
                return removed
            logger.info("record_index.v2.purge_conflicts", extra={"store": "opensearch", "org_id": org_id,
                                                                  "conflicts": conflicts, "attempt": attempt})
        raise PurgeNotFinished(f"documents changed during each of {OS_PURGE_PASSES} delete passes")

    async def read(self, org_id: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        ids = [doc_id(org_id, rid) for rid in dict.fromkeys(record_ids)]
        if not ids:
            return {}
        try:
            got = await self._client().mget(index=INDEX, body={"ids": ids}, realtime=True)
        except NotFoundError:
            return {}
        docs = got.get("docs", ())
        if any("error" in d for d in docs):
            # A shard that could not answer says nothing about whether the document exists.
            raise RecordIndexReadError("the store could not read every document")
        return {d["_source"][RECORD_ID_FIELD]: d["_source"] for d in docs if d.get("found")}

    async def versions(self, org_id: str, connector_id: str, *, after: str | None, limit: int) -> list[VersionRow]:
        if after is None:
            # A listing starts from what the last refresh made searchable: refresh once at its start so a document
            # written just before is listed.
            try:
                await self._refresh()
            except NotFoundError:
                return []
        body: dict[str, Any] = {"query": _org_query(org_id, connector_id), "size": int(limit),
                                "sort": [{RECORD_ID_FIELD: "asc"}],
                                "_source": [RECORD_ID_FIELD, FENCE_FIELD, DOC_HASH_FIELD, TOMBSTONE_FIELD]}
        if after is not None:
            body["search_after"] = [after]
        hits = (await self._client().search(index=INDEX, body=body))["hits"]["hits"]
        return [VersionRow(h["_source"][RECORD_ID_FIELD], int(h["_source"][FENCE_FIELD]), h["_source"].get(DOC_HASH_FIELD) or "",
                           bool(h["_source"].get(TOMBSTONE_FIELD))) for h in hits]

    async def holds_any(self, org_id: str, connector_id: str | None) -> bool:
        # False sends the connector to a full pass, so a document written since the last refresh must count.
        try:
            await self._refresh()
        except NotFoundError:
            return False
        got = await self._client().search(index=INDEX, body={"query": _org_query(org_id, connector_id), "size": 0,
                                                             "terminate_after": 1, "track_total_hits": 1})
        return int(got["hits"]["total"]["value"]) > 0
