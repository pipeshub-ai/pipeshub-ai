"""The memory projector: keeps the memory index equal to the authority, by reconciling, never by replaying events.

- **Wake-ups are stateless** (``catch_up``): a wake-up names a partition only. The projector asks the authority what
  changed after the partition's watermark, so a redelivered, reordered or lost wake-up changes nothing.
- **Fresh read, write, verify** (``project``): items are read fresh from the authority, embedded, written, then read
  fresh again. An item that is gone by then (erased during a slow embed) is deleted by filter, so a write can never
  bring back an erased item for longer than the verify takes; one whose version moved is projected again.
- **Tombstones** reach the projector as changed ids the authority no longer holds: they are deleted by filter.
- **Per-partition reconciliation** (``reconcile``) on a period: every point the authority does not hold at its version
  and epoch is deleted, every item missing is projected. An orphan left by a crash between the write and the verify
  lives at most one period.
- **Removal does not need the harness** (``MemoryRemover``): an org whose harness is off still gets the deletes and the owner
  sweep of these passes, and no write.
- **Owner sweep** (``sweep``): partitions whose owner is gone are deleted whole, whatever the watermarks say.
- The watermark moves only when the pass ended under the epoch it began with and every item verified.
- **A pass an org-scoped reset overtook writes nothing more** (``_write``): the org's generation and stored embedding
  model are read again after each embed, right before the write, and a pass whose generation is gone, whose reset is in
  progress, or whose embedder no longer matches the stored model stops incomplete. If a batch still lands in either short
  window around a reset (check-to-commit or reset-to-save), the reconciler recovers it: held points whose ``embeddingModel``
  does not match the configured model are deleted (after confirming the stored model configuration fresh, so a worker with
  a stale cache never deletes a newer model's points) before any new-model write runs, freeing the org's space on stores
  with one embedding space per org.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app.core.org_context import for_org
from app.modules.memory_index.watermarks import Watermark
from app.services.vector_db.errors import SpaceMismatch
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Sequence

    from app.modules.memory_index.authority import MemoryAuthority
    from app.modules.memory_index.index import MemoryIndex
    from app.modules.memory_index.items import MemoryItem, PartitionKey
    from app.modules.memory_index.watermarks import ProjectionWatermarks
    from app.services.vector_db.collection_epoch import Fence
    from app.services.vector_db.models import SparseVector

DEFAULT_RECONCILE_PERIOD_SECONDS = 86400.0  # design 10.1 N3: daily by default, configurable
_LIST_PAGE = 1000
_EMBED_BATCH = 64
_SETTLE_ROUNDS = 3


class MemoryEmbedder(Protocol):
    model: str
    dimension: int

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...

    # A search's question, embedded as a query: a local embedding server encodes it ahead of indexing batches.
    async def embed_query(self, text: str) -> list[float]: ...


class SparseMemoryEmbedder(Protocol):
    async def embed_documents(self, texts: list[str]) -> list[SparseVector]: ...

    async def embed_query(self, text: str) -> SparseVector: ...


@dataclass(frozen=True)
class RoundResult:
    """One org's round: partitions reconciled to completion, passes that failed (each logged) or stayed incomplete, partitions
    swept, and swept partitions whose delete failed (left for the next round)."""

    reconciled: int
    failed: int
    swept: int
    incomplete: int = 0
    sweep_failed: int = 0


@dataclass(frozen=True)
class PassResult:
    """``complete`` when every item verified under one epoch, so the watermark could move."""

    complete: bool
    projected: int = 0
    deleted: int = 0


class _Superseded(Exception):
    """An org-scoped reset since the pass read its generation: nothing more of this pass may be written."""


class MemoryRemover:
    """The passes of an org whose agent harness is off: they delete what the authority no longer holds and write nothing, so
    they need no embedding model. The watermark never moves on: the first pass with the harness on again reads every change made
    meanwhile, or the whole partition where a pass deleted something."""

    def __init__(self, index: MemoryIndex, authority: MemoryAuthority, logger: logging.Logger) -> None:
        self._index = index
        self._authority = authority
        self._logger = logger

    async def catch_up(self, org_id: str, partition: PartitionKey) -> PassResult:
        """Delete the partition's points of items the authority no longer holds."""
        held = {h.item_id for h in await self._index.indexed(org_id, partition)}
        if not held:
            return PassResult(complete=True)
        _, listed = await self._listing(org_id, partition)
        # The listing is a snapshot, so an item it did not see is deleted only when a fresh read also lacks it.
        unlisted = sorted(held - listed.keys())
        live = await self._authority.read(org_id, partition, unlisted) if unlisted else {}
        gone = [i for i in unlisted if i not in live]
        if gone:
            await self._index.outdate(org_id, partition)  # a store that refuses this deletes nothing: the retry still finds the items
            try:
                await self._index.delete_items(org_id, partition, gone)
            finally:
                # The harness may be on again by now: a projector that put one of these back before the delete vouches for it by
                # its watermark. With that outdated, its next pass is a full one and writes the item again.
                await self._index.outdate(org_id, partition)
        return PassResult(complete=True, deleted=len(gone))

    async def reconcile_due(self, org_id: str) -> RoundResult:
        """Every partition the index holds, then the sweep. A partition whose pass fails is logged and counted, and the round goes on."""
        # shortcut: reads every held partition each round; keep a due time per partition if orgs with the harness off hold many points.
        reconciled = failed = 0
        held = await self._index.partitions_held(org_id)
        for partition in sorted(held, key=str):
            try:
                await self.catch_up(org_id, partition)
                reconciled += 1
            except Exception as e:
                failed += 1
                log_failure(self._logger, "memory_index.partition_reconcile_failed", e, include_error_text=False,
                            org_id=org_id, partition_kind=partition.kind)
        swept, sweep_failed = await self._sweep(org_id, held)
        return RoundResult(reconciled, failed, len(swept), sweep_failed=sweep_failed)

    async def _listing(self, org_id: str, partition: PartitionKey) -> tuple[int, dict[str, str]]:
        """The authority's live items of the partition, id to version, and the ``seq`` the listing began at."""
        # shortcut: holds the partition's item ids and versions in memory (~100 bytes each); page both sides by item id
        # once partitions pass about 10^5 entries.
        wanted: dict[str, str] = {}
        cursor: str | None = None
        seq: int | None = None
        while True:
            page = await self._authority.list_partition(org_id, partition, cursor, _LIST_PAGE)
            seq = page.seq if seq is None else seq
            wanted.update(page.versions)
            cursor = page.next_cursor
            if not cursor:
                return seq, wanted

    async def sweep(self, org_id: str, held: set[PartitionKey] | None = None) -> list[PartitionKey]:
        """Delete every partition the index holds whose owner is gone (an erased person's in-flight writes included)."""
        return (await self._sweep(org_id, held))[0]

    async def _sweep(self, org_id: str, held: set[PartitionKey] | None) -> tuple[list[PartitionKey], int]:
        held = await self._index.partitions_held(org_id) if held is None else held
        if not held:
            return [], 0
        alive = await self._authority.existing(org_id, sorted(held, key=str))
        swept: list[PartitionKey] = []
        failed = 0
        for partition in sorted(held - alive, key=str):
            try:  # one partition that cannot be deleted must not keep the others: it stays held, so the next round finds it
                await self._index.delete_partition(org_id, partition)
                swept.append(partition)
            except Exception as e:
                failed += 1
                log_failure(self._logger, "memory_index.sweep_partition_failed", e, include_error_text=False,
                            org_id=org_id, partition_kind=partition.kind)
        return swept, failed

    async def tick(self, org_ids: Sequence[str]) -> None:
        """One reconciliation round over the orgs; an org that fails is logged and left to the next round."""
        for org_id in org_ids:
            try:
                with for_org(org_id, job="memory_reconcile"):
                    result = await self.reconcile_due(org_id)
                if result.failed or result.incomplete or result.sweep_failed:
                    self._logger.warning("memory_index.reconcile_round", extra={
                        "org_id": org_id, "reconciled": result.reconciled, "failed": result.failed, "incomplete": result.incomplete,
                        "swept": result.swept, "sweep_failed": result.sweep_failed})
            except Exception as e:
                log_failure(self._logger, "memory_index.reconcile_failed", e, include_error_text=False, org_id=org_id)


class MemoryProjector(MemoryRemover):
    def __init__(
        self,
        index: MemoryIndex,
        authority: MemoryAuthority,
        embedder: MemoryEmbedder,
        watermarks: ProjectionWatermarks,
        logger: logging.Logger,
        *,
        period_seconds: float = DEFAULT_RECONCILE_PERIOD_SECONDS,
        clock: Callable[[], float] = time.time,
        sparse: SparseMemoryEmbedder | None = None,
        configured_model: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        super().__init__(index, authority, logger)
        self._embedder = embedder
        self._watermarks = watermarks
        self._period = period_seconds
        self._clock = clock
        self._sparse = sparse if getattr(index, "keeps_sparse", False) else None
        self._configured_model = configured_model

    # -- one wake-up -----------------------------------------------------------------------------------------

    async def catch_up(self, org_id: str, partition: PartitionKey) -> PassResult:
        """Bring one partition up to the authority's current ``seq``: the changes since its watermark, or a full pass.

        A wake-up is a hint (unsigned while ENVELOPE_SIGN is off): a partition without a watermark that the authority never
        marked (``seq`` 0) gets no pass and no state, so a forged key cannot make one. Node marks a partition before it sends
        its first wake-up. Points held under such a key are the round's sweep's."""
        mark = await self._watermarks.get(self._index.collection, org_id, partition)
        if mark is None:
            first = await self._authority.changes_since(org_id, partition, 0)
            if first is not None and first.seq == 0:
                return PassResult(complete=True)
        await self._index.ensure(org_id, self._embedder.dimension, self._embedder.model)
        fence = await self._index.fence()
        generation = await self._index.generation(org_id)
        if (
            mark is None
            or mark.epoch != fence.token
            or mark.generation != generation
            or (bool(self._embedder.model) and mark.model != self._embedder.model)
        ):
            return await self.reconcile(org_id, partition)
        feed = await self._authority.changes_since(org_id, partition, mark.seq)
        if feed is None:
            return await self.reconcile(org_id, partition)
        result = await self.project(org_id, partition, feed.item_ids, fence, generation) if feed.item_ids else PassResult(complete=True)
        # An empty feed still moves the watermark to the seq it is as of.
        if result.complete and not await self._advance(org_id, partition, fence, generation, feed.seq, full=False):
            return PassResult(False, result.projected, result.deleted)
        return result

    # -- fresh read, write, verify ---------------------------------------------------------------------------

    async def project(self, org_id: str, partition: PartitionKey, item_ids: Sequence[str], fence: Fence, generation: int = 0) -> PassResult:
        """Make these items' points equal to the authority: read fresh, delete the absent, write the live, then read the same ids
        again and check the index. Whatever moved meanwhile (erased during the embed, changed, re-created after a tombstone, or
        removed from the index by another pass) is settled in another round; a pass that cannot settle is not complete."""
        pending = sorted(set(item_ids))
        projected = deleted = 0
        for _ in range(_SETTLE_ROUNDS):
            live = await self._authority.read(org_id, partition, pending)
            absent = [i for i in pending if i not in live]
            await self._index.delete_items(org_id, partition, absent)
            deleted += len(absent)
            try:
                written = await self._write(org_id, list(live.values()), fence, generation)
            except _Superseded:
                return PassResult(complete=False, projected=projected, deleted=deleted)
            projected += len(written)
            now = await self._authority.read(org_id, partition, pending)
            unsettled: list[str] = []
            for item_id in pending:
                wrote, current = written.get(item_id), now.get(item_id)
                if current is None:
                    if wrote is not None:  # erased during the write: the write must not survive it
                        await self._index.delete_items(org_id, partition, [item_id])
                elif wrote is None or current.version != wrote.version:
                    if wrote is not None:  # the version written is already wrong
                        await self._index.delete_version(org_id, partition, item_id, wrote.version)
                    unsettled.append(item_id)  # changed, or re-created after its delete: projected again
            kept = [written[i] for i in pending if i in now and i not in unsettled]
            unsettled += sorted({i.item_id for i in kept} - await self._index.present(org_id, partition, kept, fence))  # removed by another pass
            if not unsettled:
                return PassResult(complete=not await self._index.moved(fence), projected=projected, deleted=deleted)
            pending = sorted(set(unsettled))
        return PassResult(complete=False, projected=projected, deleted=deleted)

    async def _write(self, org_id: str, items: list[MemoryItem], fence: Fence, generation: int) -> dict[str, MemoryItem]:
        written: dict[str, MemoryItem] = {}
        for start in range(0, len(items), _EMBED_BATCH):
            batch = items[start:start + _EMBED_BATCH]
            texts = [item.canonical_line[a:b] for item in batch for a, b in item.point_spans()]
            vectors = await self._embedder.embed(texts)
            sparse = await self._sparse.embed_documents(texts) if self._sparse is not None else None
            # Read after the embed (the slow step), right before the write: a reset for a new embedding model since this pass
            # began deleted the org's points so that its space can be replaced, and these vectors are the outgoing model's.
            if await self._index.reset_since(org_id, generation) or not await self._stored_model_matches():
                raise _Superseded
            await self._index.upsert(org_id, batch, vectors, fence, self._embedder.model, generation, sparse)
            written.update((item.item_id, item) for item in batch)
        return written

    async def _stored_model_matches(self) -> bool:
        """Whether the model in the configuration store still matches this projector's embedder (bypassing local cache)."""
        if self._configured_model is None:
            return True
        return await self._configured_model() == self._embedder.model

    async def _clear_stale_model(
        self, org_id: str, partitions: Sequence[PartitionKey],
    ) -> set[PartitionKey] | None:
        """Delete held points whose ``embeddingModel`` is not this projector's across ``partitions`` before any write.

        Returns ``None`` (deleting nothing) when the stored model configuration has moved past this projector's embedder,
        so a worker with a stale cache never deletes points of a newer model. Otherwise returns the partitions cleared
        (forgetting each partition's watermark before deleting its points so coverage never vouches for removed points).
        """
        model = self._embedder.model
        if not model or not partitions:
            return set()
        stale_by_partition: list[tuple[PartitionKey, list[str]]] = []
        for partition in partitions:
            held = await self._index.indexed(org_id, partition)
            stale = sorted({h.item_id for h in held if h.model != model})
            if stale:
                stale_by_partition.append((partition, stale))
        if not stale_by_partition:
            return set()
        if not await self._stored_model_matches():
            return None
        cleared: set[PartitionKey] = set()
        for partition, stale in stale_by_partition:
            await self._watermarks.forget(self._index.collection, org_id, partition)
            await self._index.delete_stale_model_items(org_id, partition, stale, model)
            cleared.add(partition)
        return cleared

    # -- reconciliation --------------------------------------------------------------------------------------

    async def reconcile(self, org_id: str, partition: PartitionKey) -> PassResult:
        """Make the partition equal to the authority as of the ``seq`` its listing began at."""
        await self._index.ensure(org_id, self._embedder.dimension, self._embedder.model)
        fence = await self._index.fence()
        generation = await self._index.generation(org_id)
        # The epochs known now: only these may be deleted as superseded; one made after this read belongs to another pass.
        superseded = await self._index.known_epochs() - {fence.token}
        seq, wanted = await self._listing(org_id, partition)
        if await self._index.moved(fence):
            return PassResult(complete=False)  # a reset since this pass began: what it listed is of a generation that is gone
        await self._index.delete_epochs(org_id, partition, superseded)
        held = await self._index.indexed(org_id, partition)
        model = self._embedder.model
        stale_model = sorted({h.item_id for h in held if model and h.model != model})
        if stale_model:
            if not await self._stored_model_matches():
                return PassResult(complete=False)
            await self._watermarks.forget(self._index.collection, org_id, partition)
            await self._index.delete_stale_model_items(org_id, partition, stale_model, model)
            if getattr(self._index, "model_per_org", False):
                others = sorted(await self._index.partitions_held(org_id) - {partition}, key=str)
                if await self._clear_stale_model(org_id, others) is None:
                    return PassResult(complete=False)
        current = {
            h.item_id
            for h in held
            if h.epoch == fence.token
            and h.generation == generation
            and (not model or h.model == model)
            and wanted.get(h.item_id) == h.version
        }
        # Everything else goes through project: the listing is a snapshot, so an item it did not see is deleted only when a fresh
        # read also lacks it, and one written again meanwhile is projected back.
        todo = sorted({h.item_id for h in held if h.item_id not in current} | {i for i in wanted if i not in current})
        try:
            result = await self.project(org_id, partition, todo, fence, generation) if todo else PassResult(complete=not await self._index.moved(fence))
        except SpaceMismatch:
            if not getattr(self._index, "model_per_org", False):
                raise
            others = sorted(await self._index.partitions_held(org_id) - {partition}, key=str)
            cleared = await self._clear_stale_model(org_id, others)
            if cleared is None:
                return PassResult(complete=False)
            if not cleared:
                raise
            result = await self.project(org_id, partition, todo, fence, generation)
        if result.complete and not await self._advance(org_id, partition, fence, generation, seq, full=True):
            return PassResult(False, result.projected, result.deleted)
        return result

    async def reconcile_due(self, org_id: str) -> RoundResult:
        """Reconcile every partition the authority or the index holds whose watermark is missing, of another epoch, or older
        than the period; then sweep. A partition whose pass fails is logged and counted, and the round goes on: one bad partition
        must not keep an erased owner's points in the index."""
        reconciled = failed = incomplete = 0
        epoch = (await self._index.fence()).token
        generation = await self._index.generation(org_id)
        model = self._embedder.model
        held = await self._index.partitions_held(org_id)
        # The index's partitions too: one whose last item was erased while nothing verified it holds an orphan the authority no longer lists.
        partitions = sorted(set(await self._authority.partitions(org_id)) | held, key=str)
        due_partitions: list[PartitionKey] = []
        non_periodic_due = False
        for partition in partitions:
            try:
                mark = await self._watermarks.get(self._index.collection, org_id, partition)
                # Due by the last *full* pass: incremental catch-ups move the watermark but never postpone the full pass.
                if (
                    mark is None
                    or mark.epoch != epoch
                    or mark.generation != generation
                    or (bool(model) and mark.model != model)
                ):
                    due_partitions.append(partition)
                    non_periodic_due = True
                elif self._clock() * 1000 - mark.full_at_ms >= self._period * 1000:
                    due_partitions.append(partition)
            except Exception as e:
                failed += 1
                log_failure(self._logger, "memory_index.partition_reconcile_failed", e, include_error_text=False,
                            org_id=org_id, partition_kind=partition.kind)
        if non_periodic_due and held:
            try:
                cleared = await self._clear_stale_model(org_id, sorted(held, key=str))
            except Exception as e:
                failed += 1
                log_failure(self._logger, "memory_index.stale_model_clear_failed", e, include_error_text=False,
                            org_id=org_id)
                swept, sweep_failed = await self._sweep(org_id, held)
                return RoundResult(reconciled, failed, len(swept), incomplete + len(due_partitions), sweep_failed)
            if cleared is None:
                swept, sweep_failed = await self._sweep(org_id, held)
                return RoundResult(reconciled, failed, len(swept), incomplete + len(due_partitions), sweep_failed)
            if cleared:
                due_partitions = sorted(set(due_partitions) | cleared, key=str)
        for partition in due_partitions:
            try:
                if (await self.reconcile(org_id, partition)).complete:
                    reconciled += 1
                else:
                    incomplete += 1
            except Exception as e:
                failed += 1
                log_failure(self._logger, "memory_index.partition_reconcile_failed", e, include_error_text=False,
                            org_id=org_id, partition_kind=partition.kind)
        swept, sweep_failed = await self._sweep(org_id, held)
        return RoundResult(reconciled, failed, len(swept), incomplete, sweep_failed)

    async def run(self, list_orgs: Callable[[], Awaitable[Sequence[str]]], wait_or_stop: Callable[[], Awaitable[bool]]) -> None:
        """Rounds until ``wait_or_stop`` (which waits out the interval between rounds) answers True."""
        while True:
            await self.tick(await list_orgs())
            if await wait_or_stop():
                return

    async def _advance(self, org_id: str, partition: PartitionKey, fence: Fence, generation: int, seq: int, *, full: bool) -> bool:
        """Store the watermark; False when the pass is superseded (a reset moved the epoch or the org's generation, or the
        stored embedding model changed since it began)."""
        if await self._index.moved(fence) or not await self._stored_model_matches():
            return False
        mark = Watermark(fence.token, seq, int(self._clock() * 1000), generation, model=self._embedder.model)
        return await self._watermarks.advance(self._index.collection, org_id, partition, mark, full=full)
