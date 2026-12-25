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
``fence``, so the script never meets a document without one. A document another connector holds at an older fence is
sent with that connector's whole document as well, which the script puts in its place (the record moved connectors).
The document id is ``<org>:<record>``.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from opensearchpy.exceptions import ConnectionTimeout, NotFoundError, RequestError  # type: ignore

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
    latest_per_record,
)
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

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

# Fences reach 2**63 - 1, so they are compared as longs whatever width the JSON number was parsed at. A write for another
# connector than the stored one replaces the document whole when it carries that connector's document (``params.d``) and
# the stored fence is not newer and not a hard-delete tombstone (``IndexWriterV2``); without one it changes nothing.
# Otherwise only the stored connector writes the attribute part, except a tombstone, which is written whoever holds it.
_SCRIPT = """
long stored = ctx._source.fence == null ? -1L : ((Number) ctx._source.fence).longValue();
long f = ((Number) params.f).longValue();
long top = ((Number) params.m).longValue();
boolean other = !Objects.equals(ctx._source.connectorId, params.c);
if (other && f != top) {
  if (params.d != null && stored != top && stored <= f) {
    ctx._source.clear();
    for (entry in params.d.entrySet()) { ctx._source[entry.getKey()] = entry.getValue(); }
  } else {
    ctx.op = 'none';
  }
} else if (stored < f || (stored == f && params.repair && !Objects.equals(ctx._source.doc_hash, params.h))) {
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


def tombstone(org_id: str, connector_id: str, record_id: str, deleted_at_ms: int) -> IndexDocumentV2:
    attributes = empty_attribute_part()
    attributes.update({FENCE_FIELD: MAX_FENCE, DOC_HASH_FIELD: "", TOMBSTONE_FIELD: True, DELETED_AT_FIELD: int(deleted_at_ms)})
    return IndexDocumentV2(org_id, record_id, connector_id, attributes)


async def _no_scope(org_id: str, connector_id: str, record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]:
    """A tombstone written where no document was carries no scope part: nothing reads or stamps it."""
    return {rid: {} for rid in record_ids}


def takes_over(stored: tuple[str | None, int | None], d: IndexDocumentV2) -> bool:
    """Whether ``d`` replaces a stored document held by ``stored`` = (connector, fence) whole (``IndexWriterV2``)."""
    connector_id, fence = stored
    return (connector_id != d.connector_id and fence is not None and fence != MAX_FENCE and d.fence != MAX_FENCE
            and fence <= d.fence)


def _update(d: IndexDocumentV2, scope: Mapping[str, Any] | None, *, repair: bool) -> list[dict[str, Any]]:
    attributes = {name: d.attributes[name] for name in ATTRIBUTE_PART_FIELDS}
    whole = None if scope is None else {**scope, **d.identity(), **attributes}
    body: dict[str, Any] = {"script": {"lang": "painless", "source": _SCRIPT,
                                       "params": {"f": d.fence, "h": d.doc_hash, "repair": repair, "a": attributes,
                                                  "c": d.connector_id, "m": MAX_FENCE, "d": whole}}}
    if whole is not None:
        body["upsert"] = whole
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
        return WriterCapabilities(serves_readers=False, conditional_upsert=True, write_deadline_s=self.write_deadline_s)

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
        deadline = time.monotonic() + self.write_deadline_s
        latest = latest_per_record(docs)
        for i in range(0, len(latest), OS_WRITE_BATCH):
            await self._write(latest[i:i + OS_WRITE_BATCH], insert_scope, outcome, repair=repair, deadline=deadline)
        return outcome

    async def delete_fenced(self, org_id: str, connector_id: str, record_ids: Sequence[str], *,
                            deleted_at_ms: int) -> FencedWriteOutcome:
        docs = [tombstone(org_id, connector_id, rid, deleted_at_ms) for rid in dict.fromkeys(record_ids)]
        return await self.upsert_attributes_fenced(docs, insert_scope=_no_scope)

    async def _write(self, docs: list[IndexDocumentV2], insert_scope: InsertScope, outcome: FencedWriteOutcome, *,
                     repair: bool, deadline: float) -> None:
        client = self._client()
        ids = [doc_id(d.org_id, d.record_id) for d in docs]
        held = await self._held(ids)
        absent: dict[tuple[str, str], list[str]] = {}
        taking: set[str] = set()
        for d in docs:
            if (stored := held.get(doc_id(d.org_id, d.record_id))) is None or takes_over(stored, d):
                absent.setdefault((d.org_id, d.connector_id), []).append(d.record_id)
                if stored is not None:
                    taking.add(d.record_id)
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
        left = deadline - time.monotonic()
        if left <= 0:
            outcome.unproven.update(d.record_id for d in sent)
            return
        try:
            # The bulk's own timeout bounds its wait on each shard; the client's bounds the call.
            response = await client.bulk(body=actions, refresh=False, timeout=f"{max(1, int(left * 1000))}ms",
                                         request_timeout=left)
        except ConnectionTimeout:
            outcome.unproven.update(d.record_id for d in sent)
            logger.info("record_index.v2.write_timed_out", extra={"store": "opensearch", "documents": len(sent)})
            return
        counts = {"written": 0, "inserted": 0, "superseded": 0, "unproven": 0}
        noop: list[IndexDocumentV2] = []
        for d, item in zip(sent, response.get("items", ()), strict=True):
            result = item.get("update", {})
            status = int(result.get("status", 0))
            if result.get("result") == "created":
                outcome.written.add(d.record_id)
                outcome.inserted.add(d.record_id)
                counts["inserted"] += 1
            elif result.get("result") == "updated":
                outcome.written.add(d.record_id)
                if d.record_id in taking:
                    # Replaced whole with this connector's scope part: it needs that connector's stamp, as an insert does.
                    outcome.inserted.add(d.record_id)
                    counts["inserted"] += 1
            elif result.get("result") == "noop":
                noop.append(d)
            elif status in (404, 409, 429):
                # Gone since the page was read (a purge), still contended after the retries, or the store shed the
                # write: nothing proves it either way.
                outcome.unproven.add(d.record_id)
                counts["unproven"] += 1
            else:
                raise RecordIndexWriteError(f"record index write failed with status {status}")
        if noop:
            # A refusal by the fence is proof; a document another connector holds that this write would take over once it
            # has that connector's scope part (it moved there since the page was read) is not.
            now = await self._held([doc_id(d.org_id, d.record_id) for d in noop])
            for d in noop:
                stored = now.get(doc_id(d.org_id, d.record_id))
                # The fence is part of the proof: between the no-op and this read, another write can have replaced the
                # document with a lower fence of the same connector, which is no proof this write is superseded.
                proven = (stored is not None and stored[1] is not None and stored[1] >= d.fence
                          and not takes_over(stored, d))
                (outcome.superseded if proven else outcome.unproven).add(d.record_id)
                counts["superseded" if proven else "unproven"] += 1
        counts["written"] = sum(1 for d in sent if d.record_id in outcome.written)
        logger.debug("record_index.v2.write", extra={"store": "opensearch", "documents": len(docs), **counts})

    async def _held(self, ids: list[str]) -> dict[str, tuple[str | None, int | None]]:
        """(connector, fence) of each stored document of ``ids``, read in real time; an id with no document is left out."""
        got = await self._client().mget(index=INDEX, body={"ids": ids}, _source_includes=[CONNECTOR_FIELD, FENCE_FIELD],
                                        realtime=True)
        held: dict[str, tuple[str | None, int | None]] = {}
        for found in got.get("docs", ()):
            if found.get("found"):
                source = found.get("_source") or {}
                fence = source.get(FENCE_FIELD)
                held[found["_id"]] = (source.get(CONNECTOR_FIELD), None if fence is None else int(fence))
        return held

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

    async def versions(self, org_id: str, connector_id: str | None, *, after: str | None, limit: int) -> list[VersionRow]:
        if after is None:
            # A listing starts from what the last refresh made searchable: refresh once at its start so a document
            # written just before is listed.
            try:
                await self._refresh()
            except NotFoundError:
                return []
        body: dict[str, Any] = {"query": _org_query(org_id, connector_id), "size": int(limit),
                                "sort": [{RECORD_ID_FIELD: "asc"}],
                                "_source": [RECORD_ID_FIELD, CONNECTOR_FIELD, FENCE_FIELD, DOC_HASH_FIELD, TOMBSTONE_FIELD]}
        if after is not None:
            body["search_after"] = [after]
        hits = (await self._client().search(index=INDEX, body=body))["hits"]["hits"]
        return [VersionRow(h["_source"][RECORD_ID_FIELD], int(h["_source"][FENCE_FIELD]), h["_source"].get(DOC_HASH_FIELD) or "",
                           bool(h["_source"].get(TOMBSTONE_FIELD)), h["_source"].get(CONNECTOR_FIELD) or "") for h in hits]

    async def holds_any(self, org_id: str, connector_id: str | None) -> bool:
        # False sends the connector to a full pass, so a document written since the last refresh must count.
        try:
            await self._refresh()
        except NotFoundError:
            return False
        got = await self._client().search(index=INDEX, body={"query": _org_query(org_id, connector_id), "size": 0,
                                                             "terminate_after": 1, "track_total_hits": 1})
        return int(got["hits"]["total"]["value"]) > 0
