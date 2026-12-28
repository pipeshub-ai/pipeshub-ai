"""``MemoryIndex``: memory's points in the managed ``CollectionType.MEMORY`` collection, on any vector store.

Rules this keeps (MEM-V2 V1.3):

- Every call names a partition key, and every filter pins ``metadata.orgId`` and the partition. The one exception is
  ``partitions_held``: the owner sweep's job is to find partitions nobody names any more.
- Deletes are by filter only (the stores have no delete by id), so they take every span point of an item.
- The collection goes through ``CollectionRegistry`` (manifest, dimension and embedder guard, payload indexes) and every
  point is tagged with the collection's epoch (``metadata.embedEpoch``): the epoch is the index's generation.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from app.core.org_context import spawn_detached
from app.modules.memory_index.exact_field import CanonicalLineOnly, ExactField
from app.modules.memory_index.items import (
    MemoryItem,
    PartitionKey,
    base_point_id,
    payload_of,
)
from app.modules.retrieval import degraded_notice
from app.services.vector_db.collections import CollectionType
from app.services.vector_db.const.const import EMBED_EPOCH_FIELD, ORG_ID_FIELD
from app.services.vector_db.memory_fields import (
    MEMORY_ITEM_ID_FIELD,
    MEMORY_ITEM_KIND_FIELD,
    MEMORY_ITEM_LAYOUT_FIELD,
    MEMORY_ITEM_VERSION_FIELD,
    MEMORY_OWNER_ID_FIELD,
    MEMORY_PARTITION_KEY_FIELD,
    MEMORY_RECORD_ID_FIELD,
    MEMORY_SAID_AT_FIELD,
    MEMORY_SCOPE_FIELD,
    MEMORY_SPEAKER_FIELD,
)
from app.services.vector_db.models import (
    HybridSearchRequest,
    SearchFailureKind,
    SparseVector,
    VectorPoint,
)
from app.services.vector_db.strategy import RecordContext

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.modules.memory_index.watermarks import ProjectionWatermarks
    from app.services.vector_db.collection_epoch import CollectionEpochs, Fence
    from app.services.vector_db.collection_registry import CollectionRegistry
    from app.services.vector_db.interface.vector_db import IVectorDBService

_SCROLL_PAGE = 512
# Ids per delete request: a filter's IN-list stays well under every store's limit.
_DELETE_BATCH = 256
# A search first reads this many span hits per part asked for, and widens while spans of the same parts crowd out the rest,
# up to ``_MAX_SPAN_HITS``.
_SPANS_PER_PART = 4
_MAX_SPAN_HITS = 400


class Outcome(str, Enum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True)
class Coverage:
    """Whether the index may answer ``none`` for a partition; ``reason`` is ``index_rebuilding`` or ``index_lagging``."""

    outcome: Outcome
    reason: str | None = None
    # The index a complete answer vouches for (epoch token, org generation): a search reads coverage before and after its
    # reads, and a reset or rebuild between them changes it even when both reads say complete.
    state: tuple[str, int] | None = None


@dataclass(frozen=True)
class SaidRange:
    """When a part was said, as a closed-open range of epoch milliseconds UTC; ``None`` leaves that end open."""

    start_ms: int | None = None
    end_ms: int | None = None

    def __post_init__(self) -> None:
        if self.start_ms is None and self.end_ms is None:
            raise ValueError("a said-time range names a start, an end or both")
        if any(v is not None and (type(v) is not int or v < 0) for v in (self.start_ms, self.end_ms)):
            raise ValueError("a said-time range is in epoch milliseconds")
        if self.start_ms is not None and self.end_ms is not None and self.start_ms >= self.end_ms:
            raise ValueError("a said-time range is not empty")

    def holds(self, said_at_ms: int) -> bool:
        return (self.start_ms is None or said_at_ms >= self.start_ms) and (self.end_ms is None or said_at_ms < self.end_ms)


@dataclass(frozen=True)
class MemoryHit:
    """A part found by a search: its best-ranked span (the span's text and ``[start, end)`` in the part's canonical line).
    A candidate only: the serve gate decides whether anyone may read it."""

    part_id: str
    item_kind: str
    said_at_ms: int
    span: tuple[int, int]
    text: str
    scope: str
    status: str
    record_id: str | None = None
    block_id: str | None = None
    # Whose words (``user`` or ``assistant``) and where the span's text came from (``typed``, ``pasted``, ``attached``,
    # ``unknown``, ``mixed``): what a packet marks; None where the point does not say.
    speaker: str | None = None
    origin: str | None = None


@dataclass(frozen=True)
class Nearest:
    """``nearest``'s answer: the hits, and why the store answered from less than its full search (empty when it did not)."""

    hits: list[MemoryHit]
    partial: tuple[str, ...] = ()


@dataclass(frozen=True)
class IndexedItem:
    """One item's points, grouped: ``version`` is empty when they disagree or a span is missing (the item is not current)."""

    item_id: str
    version: str
    epoch: str
    generation: int = 0
    model: str = ""


def _pin(org_id: str, partition: PartitionKey, **more: object) -> dict[str, object]:
    if not org_id:
        raise ValueError("a memory index call names its org")
    return {ORG_ID_FIELD: org_id, MEMORY_PARTITION_KEY_FIELD: str(partition), MEMORY_OWNER_ID_FIELD: partition.owner_id, **more}


class MemoryIndex:
    def __init__(
        self,
        vector_db: IVectorDBService,
        registry: CollectionRegistry,
        epochs: CollectionEpochs,
        watermarks: ProjectionWatermarks,
        exact: ExactField | None = None,
    ) -> None:
        self._db = vector_db
        self._registry = registry
        self._epochs = epochs
        self._watermarks = watermarks
        self._exact = exact or CanonicalLineOnly()
        self.collection = registry.resolve_write_collection(RecordContext(org_id="", collection_type=CollectionType.MEMORY))
        # A store with one embedding space per org (pgvector) ties the model to each org's space and refuses a write of another;
        # the shared collection's manifest then names no model, so one org's model change never relabels every org's memory.
        self.model_per_org = getattr(vector_db.get_capabilities(), "spaces_per_org", False) is True
        # Qdrant and pgvector keep a BM25 sparse vector per point for the lexical leg; the others search the text itself.
        self.keeps_sparse = getattr(vector_db.get_capabilities(), "supports_sparse_vectors", False) is True

    def leg_timed_out(self, error: BaseException) -> bool:
        """Whether a leg's read failed only because the store ran out of time: the search may go on without that leg. A
        store that cannot be reached, a bad request or anything else fails the whole search."""
        return isinstance(error, TimeoutError) or self._db.transient_search_error(error) is SearchFailureKind.TIMEOUT

    # -- generation ------------------------------------------------------------------------------------------

    async def ensure(self, org_id: str, dimension: int, model: str) -> None:
        """Create the collection on first use (and its payload indexes), recording the model in the manifest."""
        ctx = RecordContext(
            org_id=org_id, collection_type=CollectionType.MEMORY, embedding_model=self._fenced_model(model), embedding_dimension=dimension,
        )
        # Outside the caller's org: creating a collection is a deployment-level catalog write (on pgvector a jobs path run under
        # ``org_context.system``, which refuses to start inside an org's scope).
        await spawn_detached(self._registry.ensure_collection(ctx, dimension), name="memory-index-ensure")

    def _fenced_model(self, model: str) -> str | None:
        return None if self.model_per_org else model

    async def fence(self) -> Fence:
        return await self._epochs.capture(self.collection)

    async def moved(self, fence: Fence) -> bool:
        return await self._epochs.moved(fence)

    async def generation(self, org_id: str) -> int:
        """The org's generation of the projection: bumped by an org-scoped model change (the collection's epoch is not)."""
        return await self._watermarks.generation(self.collection, org_id)

    async def begin_reset(self, org_id: str) -> int:
        """Invalidate every watermark of the org at once, including one a pass still in flight would write, until ``finish_reset``."""
        return await self._watermarks.begin_reset(self.collection, org_id)

    async def finish_reset(self, org_id: str) -> int:
        return await self._watermarks.finish_reset(self.collection, org_id)

    async def outdate(self, org_id: str, partition: PartitionKey) -> None:
        """The partition reads as rebuilding until its next pass, which is then a full one."""
        await self._watermarks.outdate(self.collection, org_id, partition)

    async def reset_since(self, org_id: str, generation: int) -> bool:
        """Whether an org-scoped reset (an embedding-model change) began or finished since a pass read ``generation``: what
        that pass embedded is of the model the reset removes, and a point of it would keep the org's space (a store with one
        embedding space per org) from being replaced by the new model's first write."""
        current, resetting = await self._watermarks.generation_state(self.collection, org_id)
        return resetting or current != generation

    async def known_epochs(self) -> set[str]:
        """Every epoch token the collection has had so far: a pass reads it before it writes, so an epoch made later is not in it."""
        return set(await self._epochs.states(self.collection))

    async def coverage(self, org_id: str, partition: PartitionKey, authority_seq: int, *, model: str = "") -> Coverage:
        """``complete`` only when the partition's watermark, under the current epoch, the org's current generation, and
        (when stamped and checked) ``model``, has reached ``authority_seq``."""
        if authority_seq <= 0:
            return Coverage(Outcome.COMPLETE)
        mark = await self._watermarks.get(self.collection, org_id, partition)
        if mark is None:
            return Coverage(Outcome.INCOMPLETE, "index_lagging")
        generation, resetting = await self._watermarks.generation_state(self.collection, org_id)
        if (
            resetting
            or mark.epoch != await self._epochs.current(self.collection)
            or mark.generation != generation
            or (bool(model) and bool(mark.model) and mark.model != model)
        ):
            return Coverage(Outcome.INCOMPLETE, "index_rebuilding")
        if mark.seq < authority_seq:
            return Coverage(Outcome.INCOMPLETE, "index_lagging")
        return Coverage(Outcome.COMPLETE, state=(mark.epoch, generation))

    # -- writes ----------------------------------------------------------------------------------------------

    async def upsert(
        self, org_id: str, items: Sequence[MemoryItem], vectors: Sequence[Sequence[float]], fence: Fence, model: str,
        generation: int = 0, sparse: Sequence[SparseVector] | None = None,
    ) -> None:
        """Write every span of the items: ``vectors`` (and ``sparse``, the lexical leg's BM25 vectors on a store that keeps
        them) hold one per span, in ``item.point_spans()`` order item by item."""
        if not items:
            return
        # Read fresh right before the write: the collection may have been relabelled for another model since it was ensured.
        await self._registry.check_writer_model(self.collection, self._fenced_model(model), fence)
        spans = [(item, span) for item in items for span in item.point_spans()]
        if len(spans) != len(vectors) or (sparse is not None and len(sparse) != len(vectors)):
            raise ValueError("one vector per span")
        points = [
            VectorPoint(
                id=fence.point_id(base_point_id(org_id, item.partition, item.item_id, span)),
                dense_vector=list(vector),
                sparse_vector=sparse[n] if sparse is not None else None,
                payload=payload_of(org_id, item, span, fence, model, self._exact, generation),
            )
            for n, ((item, span), vector) in enumerate(zip(spans, vectors, strict=True))
        ]
        await self._db.upsert_points(self.collection, points)
        # The items' points of another layout under this epoch (a span a new version or split dropped) go; other epochs are
        # left to delete_epochs, so a newer epoch's points are never taken.
        for partition in {item.partition for item in items}:
            mine = [item for item in items if item.partition == partition]
            await self._delete(
                _pin(org_id, partition, **{MEMORY_ITEM_ID_FIELD: sorted({i.item_id for i in mine}), EMBED_EPOCH_FIELD: fence.token}),
                must_not={MEMORY_ITEM_LAYOUT_FIELD: sorted({i.layout() for i in mine})},
            )

    async def delete_items(self, org_id: str, partition: PartitionKey, item_ids: Sequence[str]) -> None:
        ids = sorted(set(item_ids))
        for start in range(0, len(ids), _DELETE_BATCH):
            await self._delete(_pin(org_id, partition, **{MEMORY_ITEM_ID_FIELD: ids[start:start + _DELETE_BATCH]}))

    async def delete_stale_model_items(self, org_id: str, partition: PartitionKey, item_ids: Sequence[str], model: str) -> None:
        """Delete items' points whose ``embeddingModel`` is not ``model``.

        On stores with one embedding space per org (pgvector, which filters arbitrary payload keys), ``must_not`` ensures a
        delayed delete from a concurrent reconciler never removes a replacement already written under ``model``. Other stores
        lack a payload index on ``embeddingModel`` (and drop the whole collection on a model change).
        """
        ids = sorted(set(item_ids))
        must_not: dict[str, object] | None = {"metadata.embeddingModel": model} if (self.model_per_org and model) else None
        for start in range(0, len(ids), _DELETE_BATCH):
            await self._delete(
                _pin(org_id, partition, **{MEMORY_ITEM_ID_FIELD: ids[start:start + _DELETE_BATCH]}),
                must_not=must_not,
            )

    async def delete_version(self, org_id: str, partition: PartitionKey, item_id: str, version: str) -> None:
        """Delete one projected version of an item (a write the verify found already superseded)."""
        await self._delete(_pin(org_id, partition, **{MEMORY_ITEM_ID_FIELD: item_id, MEMORY_ITEM_VERSION_FIELD: version}))

    async def delete_epochs(self, org_id: str, partition: PartitionKey, epochs: Sequence[str]) -> None:
        """The partition's points written under these (superseded) epochs: stragglers of a rebuild. Only epochs a pass knew of
        when it began are named, so the points of an epoch made since (another pass's) are never taken."""
        if epochs:
            await self._delete(_pin(org_id, partition, **{EMBED_EPOCH_FIELD: sorted(epochs)}))

    async def delete_partition(self, org_id: str, partition: PartitionKey, *, model_change: bool = False) -> None:
        """``model_change``: the org's reset for a new embedding model, made by the query service, whose login only reads the
        vector store; the points go through the store's model-change delete (``delete_points_for_model_change``)."""
        # The watermark first: one left over a partition whose points are gone would vouch for them; a failed delete raises
        # before any point goes, so a retry still finds the partition.
        await self._watermarks.deleting(self.collection, org_id, partition)  # keeps the org found by later rounds until the points are gone
        await self._watermarks.forget(self.collection, org_id, partition)
        await self._delete(_pin(org_id, partition), model_change=model_change)
        await self._watermarks.deleted(self.collection, org_id, partition)

    async def set_scope(self, org_id: str, partition: PartitionKey, record_id: str, scope: str) -> None:
        """A conversation moved: every point of its chat record takes the new scope, by filter (no key changes)."""
        if not record_id:
            raise ValueError("a scope move names the chat record")
        flt = await self._db.filter_collection(must=_pin(org_id, partition, **{MEMORY_RECORD_ID_FIELD: record_id}))
        await self._db.set_payload(self.collection, {MEMORY_SCOPE_FIELD: scope}, flt, refresh=True)

    async def _delete(self, must: dict[str, object], must_not: dict[str, object] | None = None, *, model_change: bool = False) -> None:
        if not await self._db.collection_exists(self.collection):
            return
        flt = await self._db.filter_collection(must=must, must_not=must_not)
        if model_change:
            await self._db.delete_points_for_model_change(self.collection, flt)
        else:
            await self._db.delete_points(self.collection, flt, refresh=True)

    # -- reads -----------------------------------------------------------------------------------------------

    async def indexed(self, org_id: str, partition: PartitionKey) -> list[IndexedItem]:
        """The partition's items, one per item and epoch however many span points it has, paged to exhaustion."""
        if not await self._db.collection_exists(self.collection):
            return []
        await self._db.make_searchable(self.collection)
        flt = await self._db.filter_collection(must=_pin(org_id, partition))
        fields = [
            f"metadata.{k}"
            for k in ("itemId", "itemVersion", "embedEpoch", "memoryGeneration", "itemLayout", "spanCount", "embeddingModel")
        ]
        points: dict[tuple[str, str], list[tuple[str, int, object, object, str]]] = {}
        offset: str | None = None
        while True:
            page = await self._db.scroll(self.collection, flt, _SCROLL_PAGE, offset=offset, with_payload=fields)
            for point in page.points:
                meta = (point.payload or {}).get("metadata") or {}
                if meta.get("itemId"):
                    gen = meta.get("memoryGeneration")
                    epoch = str(meta.get("embedEpoch") or "")
                    points.setdefault((str(meta["itemId"]), epoch), []).append((
                        str(meta.get("itemVersion") or ""),
                        int(gen) if isinstance(gen, (int, float, str)) and str(gen).lstrip("-").isdigit() else 0,
                        meta.get("itemLayout"), meta.get("spanCount"), str(meta.get("embeddingModel") or "")))
            offset = page.next_offset
            if not offset or not page.points:
                break
        found: list[IndexedItem] = []
        for (item_id, epoch), held in points.items():
            version, generation, _, count, model = held[0]
            # Current only when every span is there and all agree: a part cut short or of mixed layouts is written again.
            whole = len(set(held)) == 1 and isinstance(count, int) and count == len(held)
            same_model = model if len({row[4] for row in held}) == 1 else ""
            found.append(IndexedItem(item_id, version if whole else "", epoch, generation, same_model))
        return found

    async def present(self, org_id: str, partition: PartitionKey, items: Sequence[MemoryItem], fence: Fence) -> set[str]:
        """Which of the items have every span's point of this epoch in the store, by id (sees writes not yet searchable)."""
        if not items:
            return set()
        _pin(org_id, partition)
        by_point = {fence.point_id(base_point_id(org_id, partition, i.item_id, s)): i.item_id for i in items for s in i.point_spans()}
        there = await self._db.existing_point_ids(self.collection, list(by_point))
        missing = {item_id for p, item_id in by_point.items() if p not in there}
        return {i.item_id for i in items} - missing

    async def nearest(
        self, org_id: str, partition: PartitionKey, vector: Sequence[float], *, limit: int,
        said: SaidRange | None = None, kinds: Sequence[str] = (), speakers: Sequence[str] = (),
    ) -> Nearest:
        """The partition's parts nearest ``vector`` under the current epoch, best first, one hit per part (its best span).
        ``said`` keeps the parts said inside the range, ``kinds`` the item kinds named, ``speakers`` the speakers named. One single-leg request: memory fuses its
        own legs (``MemorySearch``), so no store's server-side fusion or score scale decides an order. ``partial`` carries the
        store's reasons when it answered from less than its full search (a failed shard, a cut leg), with hits or without."""
        return await self._leg(
            org_id, partition, {"dense_query": list(vector)}, limit=limit, said=said, kinds=kinds, speakers=speakers,
        )

    async def matching(
        self, org_id: str, partition: PartitionKey, text: str, sparse: SparseVector | None, *, limit: int,
        said: SaidRange | None = None, kinds: Sequence[str] = (), speakers: Sequence[str] = (),
    ) -> Nearest:
        """The lexical leg: the partition's parts that best match ``text`` by BM25, as ``nearest`` answers. A store that keeps
        sparse vectors (``keeps_sparse``) ranks by ``sparse``, the query's BM25 vector; the others rank the stored text by
        ``text`` themselves. Each store reads only the field it searches, so both go."""
        return await self._leg(
            org_id, partition, {"text_query": text, "sparse_query": sparse if self.keeps_sparse else None},
            limit=limit, said=said, kinds=kinds, speakers=speakers,
        )

    async def _leg(
        self, org_id: str, partition: PartitionKey, query: dict[str, object], *, limit: int,
        said: SaidRange | None, kinds: Sequence[str], speakers: Sequence[str] = (),
    ) -> Nearest:
        if limit <= 0:
            raise ValueError("a search asks for at least one part")
        if not await self._db.collection_exists(self.collection):
            return Nearest([])
        # Read, never captured: a capture makes the epoch, which is the projector's to do. With none, no point was ever written.
        epoch = await self._epochs.current(self.collection)
        if epoch is None:
            return Nearest([])
        narrow = {MEMORY_ITEM_KIND_FIELD: sorted(set(kinds))} if kinds else {}
        if speakers:
            narrow[MEMORY_SPEAKER_FIELD] = sorted(set(speakers))
        ranges = {MEMORY_SAID_AT_FIELD: (said.start_ms, said.end_ms)} if said else None
        flt = await self._db.filter_collection(must=_pin(org_id, partition, **{EMBED_EPOCH_FIELD: epoch}, **narrow), ranges=ranges)
        # Spans of one part compete for places, and a part may have any number of them: the request widens until ``limit``
        # distinct parts are found, the store has no more spans to give, or the span cap is reached.
        asked = min(limit * _SPANS_PER_PART, _MAX_SPAN_HITS)
        while True:
            with degraded_notice.collect() as noted:
                [results] = await self._db.query_nearest_points(
                    self.collection, [HybridSearchRequest(filter=flt, limit=asked, **query)])  # type: ignore[arg-type]
            hits: dict[str, MemoryHit] = {}
            for result in results:
                hit = _hit((result.payload or {}), said)
                if hit is not None and hit.part_id not in hits:
                    hits[hit.part_id] = hit
                    if len(hits) == limit:
                        break
            if len(hits) >= limit or len(results) < asked or asked >= _MAX_SPAN_HITS:
                partial = [*noted, *(r.degraded for r in results if r.degraded)]
                return Nearest(list(hits.values()), tuple(dict.fromkeys(partial)))
            asked = min(asked * 2, _MAX_SPAN_HITS)

    async def partitions_held(self, org_id: str) -> set[PartitionKey]:
        """Every partition the org has points in (the owner sweep's listing: the only call without a partition)."""
        if not org_id:
            raise ValueError("a memory index call names its org")
        if not await self._db.collection_exists(self.collection):
            return set()
        await self._db.make_searchable(self.collection)
        flt = await self._db.filter_collection(must={ORG_ID_FIELD: org_id})
        held: set[PartitionKey] = set()
        offset: str | None = None
        while True:
            page = await self._db.scroll(self.collection, flt, _SCROLL_PAGE, offset=offset, with_payload=[MEMORY_PARTITION_KEY_FIELD])
            for point in page.points:
                raw = ((point.payload or {}).get("metadata") or {}).get("partitionKey")
                try:
                    held.add(PartitionKey.parse(raw))
                except ValueError:
                    continue
            offset = page.next_offset
            if not offset or not page.points:
                return held


def _hit(payload: dict, said: SaidRange | None) -> MemoryHit | None:
    """A span point's payload as a hit; ``None`` for a point that does not say which part it is or when it was said, or (a store
    that filtered loosely) one outside the range asked."""
    meta = payload.get("metadata") or {}
    part_id = meta.get("partId") or meta.get("itemId")
    said_at, start, end = (_whole(meta.get(k)) for k in ("saidAt", "spanStart", "spanEnd"))
    if not isinstance(part_id, str) or not part_id or said_at is None or start is None or end is None:
        return None
    if said is not None and not said.holds(said_at):
        return None
    return MemoryHit(
        part_id=part_id, item_kind=str(meta.get("itemKind") or ""), said_at_ms=said_at, span=(start, end),
        text=str(payload.get("page_content") or ""), scope=str(meta.get("scope") or ""), status=str(meta.get("status") or ""),
        record_id=meta.get("recordId") or None, block_id=meta.get("blockId") or None,
        speaker=meta.get("speaker") or None, origin=meta.get("origin") or None,
    )


def _whole(value: object) -> int | None:
    """An integer payload value as the stores return it (an int, a whole float, or digits where a store keeps text)."""
    if type(value) is int:
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None
