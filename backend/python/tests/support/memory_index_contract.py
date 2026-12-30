"""The memory index scenarios (MEM-V2 V1.3, T-5 and T-5b), run on any ``IVectorDBService``.

``tests/unit/modules/memory_index/test_memory_index_contract.py`` runs them on the in-memory store,
``tests/integration/vector_db/test_memory_index_real_stores.py`` on Qdrant, OpenSearch, Redis and pgvector. A subclass
supplies ``vector_service``. Each scenario has a negative control: the same oracle run against a projector without the
step under test (no verify, no reconciliation, no sweep) must fail, which shows the oracle bites.

Points are read back with ``MemoryIndex.indexed`` (a filtered scroll on the store), never from a model of the store.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import OrgContext, for_org, spawn_detached
from app.modules.memory_index.index import MemoryIndex, Outcome, SaidRange
from app.modules.memory_index.items import MemoryItem, PartitionKey
from app.modules.memory_index.passages import PASSAGE_CHARS, passages
from app.modules.memory_index.projector import (
    MemoryProjector,
    MemoryRemover,
    PassResult,
)
from app.modules.memory_index.search import MemorySearch, SearchOutcome
from app.modules.memory_index.wakeup import MemoryWakeUpHandler
from app.modules.memory_index.watermarks import ProjectionWatermarks
from app.services.messaging.config import StreamMessage
from app.services.vector_db.collection_epoch import CollectionEpochs
from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.collections import FIXED_NAME_TYPES, CollectionType
from app.services.vector_db.models import (
    CollectionConfig,
    HybridSearchRequest,
    SparseVector,
)
from app.services.vector_db.org_delete import count_fixed_name_points, delete_filtered
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from tests.support.embedding_config import config_service as kv_config_service
from tests.support.log_capture import failure_line
from tests.support.memory_authority import InMemoryMemoryAuthority

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.services.vector_db.interface.vector_db import IVectorDBService
    from app.services.vector_db.strategy import CollectionStrategy

DIM = 8
MODEL = "stub:hash"
logger = logging.getLogger("memory-index-contract")


class StubEmbedder:
    model = MODEL
    dimension = DIM

    def __init__(self) -> None:
        self.before_embed: Callable[[], Awaitable[None]] | None = None

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self.before_embed is not None:
            hook, self.before_embed = self.before_embed, None
            await hook()
        out = []
        for text in texts:
            digest = hashlib.sha256(text.encode()).digest()
            out.append([1.0 + b / 255.0 for b in digest[:DIM]])
        return out

    async def embed_query(self, text: str) -> list[float]:
        [vector] = await self.embed([text])
        return vector


class StubSparse:
    """BM25's shape without its model: one dimension per lower-cased word, weight 1, the same for a part and a query."""

    @staticmethod
    def _vector(text: str) -> SparseVector:
        words = sorted({int.from_bytes(hashlib.sha256(w.encode()).digest()[:3], "big") for w in text.lower().split()})
        return SparseVector(indices=words, values=[1.0] * len(words))

    async def embed_documents(self, texts: list[str]) -> list[SparseVector]:
        return [self._vector(t) for t in texts]

    async def embed_query(self, text: str) -> SparseVector:
        return self._vector(text)


class _Prefixed(SingleCollectionStrategy):
    """The default strategy under names of this run's own."""

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix

    def resolve_write_collection(self, ctx) -> str:
        return f"{self._prefix}_{ctx.collection_type.value}"

    def fixed_collection_name(self, collection_type: CollectionType) -> str:
        return f"{self._prefix}_{collection_type.value}"


class _NoVerify(MemoryProjector):
    """Negative control: check-then-write, no read after the write."""

    async def project(self, org_id, partition, item_ids, fence, generation=0):  # noqa: ANN202
        live = await self._authority.read(org_id, partition, sorted(set(item_ids)))
        await self._index.delete_items(org_id, partition, [i for i in item_ids if i not in live])
        await self._write(org_id, list(live.values()), fence, generation)
        return PassResult(complete=True)


class _NoSweep(MemoryProjector):
    """Negative control: the round without its owner sweep."""

    async def _sweep(self, org_id, held):  # noqa: ANN202
        return [], 0


class _Crash(Exception):
    pass


class _CrashBeforeVerify(MemoryProjector):
    """Writes, then dies before the verify (the kill between upsert and verify)."""

    async def project(self, org_id, partition, item_ids, fence, generation=0):  # noqa: ANN202
        live = await self._authority.read(org_id, partition, sorted(set(item_ids)))
        await self._write(org_id, list(live.values()), fence, generation)
        raise _Crash


def wake_up(org_id: str, partition: PartitionKey) -> StreamMessage:
    """A wake-up as the consumer hands it over: the envelope's verified org context, the partition in the payload."""
    return StreamMessage(eventType="memoryIndexWakeUp", payload={"partitionKey": str(partition)},
                         org_ctx=OrgContext(org_id, None, "service", "envelope", "-"))


class World:
    def __init__(self, service: IVectorDBService, backend: str, prefix: str | None = None, config: object | None = None,
                 strategy: CollectionStrategy | None = None) -> None:
        # Tests of one class may share a collection (``prefix`` and the KV ``config`` holding its manifest and epochs): each
        # has an org of its own, and every call pins the org.
        self.service, self.backend = service, backend
        self.org = uuid.uuid4().hex[:24]  # an ObjectId-shaped org: pgvector refuses any other
        self.prefix = prefix or f"mi_{uuid.uuid4().hex[:8]}"
        self.config = config or kv_config_service()
        self.registry = CollectionRegistry(
            vector_db_service=service,
            strategy=strategy or _Prefixed(self.prefix),
            collection_config_factory=lambda size: CollectionConfig(
                embedding_size=size, enable_sparse=service.get_capabilities().supports_sparse_vectors,
            ),
            manifest_store=CollectionManifestStore(self.config, logger),
            logger=logger,
        )
        self.epochs = CollectionEpochs(self.config, logger)
        self.watermarks = ProjectionWatermarks(self.config)
        self.index = MemoryIndex(service, self.registry, self.epochs, self.watermarks)
        self.authority = InMemoryMemoryAuthority()
        self.embedder = StubEmbedder()
        # A store that ranks the lexical leg by sparse vectors gets them written, as the worker's host writes BM25's.
        self.sparse = StubSparse() if self.index.keeps_sparse else None
        self.clock = [1_000_000.0]

    def projector(self, cls: type[MemoryProjector] = MemoryProjector, period: float = 3600.0) -> MemoryProjector:
        return cls(self.index, self.authority, self.embedder, self.watermarks, logger,
                   period_seconds=period, clock=lambda: self.clock[0], sparse=self.sparse)

    def item(self, partition: PartitionKey, n: int, version: str = "v1", **kw: object) -> MemoryItem:
        line = str(kw.pop("canonical_line", f"line {n} {version}"))
        # Two points per item by default (a part plus its spans), so every scenario runs with several points per part.
        defaults = {"kind": "part", "scope": "personal", "status": "active", "record_id": f"chat-{n % 2}", "block_id": f"b{n}",
                    "said_at_ms": SAID_AT_MS + n, "spans": ((0, 4), (5, len(line)))}
        defaults.update(kw)
        return MemoryItem(f"item-{n}", partition, version=version, canonical_line=line, **defaults)  # type: ignore[arg-type]

    async def points(self, partition: PartitionKey, item_id: str) -> list[dict]:
        """Every point of one item, as the store holds them (text and metadata)."""
        with for_org(self.org, job="test"):
            await self.service.make_searchable(self.index.collection)
            flt = await self.service.filter_collection(must={
                "metadata.orgId": self.org, "metadata.partitionKey": str(partition), "metadata.itemId": item_id})
            page = await self.service.scroll(self.index.collection, flt, 100)
        return sorted((p.payload for p in page.points), key=lambda p: (p["metadata"]["spanStart"], p["metadata"]["spanEnd"]))

    async def held(self, partition: PartitionKey) -> dict[str, str]:
        with for_org(self.org, job="test"):
            return {h.item_id: h.version for h in await self.index.indexed(self.org, partition)}

    def live(self, partition: PartitionKey) -> dict[str, str]:
        return {i: it.version for i, it in self.authority.items.get((self.org, partition), {}).items()}

    async def run(self, coro: Awaitable[PassResult]) -> PassResult:
        with for_org(self.org, job="test"):
            return await coro

    async def drop(self) -> None:
        # Outside every org: dropping a collection is a catalog write (a jobs path on pgvector).
        await spawn_detached(self._drop(), name="memory-index-test-drop")

    async def _drop(self) -> None:
        for entry in await self.registry.list_managed_collections(fresh=True):
            if entry.collection_type == CollectionType.MEMORY.value:
                await self.registry.delete_collection(entry.name)


SAID_AT_MS = 1_766_400_000_000  # 2025-12-22T10:40:00Z, epoch ms UTC
PERSON = PartitionKey("person", "u1")
OTHER = PartitionKey("person", "u2")
TEAM_SAME_ID = PartitionKey("team", "u1")  # PERSON's owner id, another kind


class MemoryIndexContract:
    backend = "in-memory"

    @pytest.fixture
    async def world(self, vector_service: IVectorDBService):  # noqa: ANN201
        w = World(vector_service, self.backend)
        yield w
        await w.drop()

    # -- T-5 ------------------------------------------------------------------------------------------------

    async def test_t5_an_item_erased_during_a_slow_embed_is_deleted_by_the_verify(self, world: World) -> None:
        await self._erased_during_embed(world, MemoryProjector)
        assert "item-1" not in await world.held(PERSON)
        assert await world.held(PERSON) == world.live(PERSON)

    async def test_t5_negative_control_check_then_write_resurrects_the_erased_item(self, world: World) -> None:
        await self._erased_during_embed(world, _NoVerify)
        assert "item-1" in await world.held(PERSON), "the oracle must catch a check-then-write projector"

    async def _erased_during_embed(self, world: World, cls: type[MemoryProjector]) -> None:
        for n in (1, 2):
            world.authority.put(world.org, world.item(PERSON, n))

        async def erase_now() -> None:
            world.authority.erase(world.org, PERSON, "item-1")
            # the erasure's own delete runs before the slow write lands
            with for_org(world.org, job="test"):
                await world.index.delete_items(world.org, PERSON, ["item-1"])

        world.embedder.before_embed = erase_now
        await world.run(world.projector(cls).catch_up(world.org, PERSON))

    async def test_a_removal_pass_deletes_what_is_gone_and_writes_nothing(self, world: World) -> None:
        for n in (1, 2):
            world.authority.put(world.org, world.item(PERSON, n))
        world.authority.put(world.org, world.item(OTHER, 3))
        for p in (PERSON, OTHER):
            await world.run(world.projector().catch_up(world.org, p))
        world.authority.erase(world.org, PERSON, "item-1")
        world.authority.put(world.org, world.item(PERSON, 4))
        remover = MemoryRemover(world.index, world.authority, logger)
        assert await world.run(remover.catch_up(world.org, PERSON)) == PassResult(complete=True, deleted=1)
        assert await world.held(PERSON) == {"item-2": "v1"}
        world.authority.erase_owner(world.org, PERSON)
        await remover.tick([world.org])
        assert await world.held(PERSON) == {} and await world.held(OTHER) == {"item-3": "v1"}

    async def test_t5_redelivered_and_reordered_wake_ups_converge(self, world: World) -> None:
        handler = MemoryWakeUpHandler(world.projector(), logger)
        wake = wake_up(world.org, PERSON)
        for n in range(1, 5):
            world.authority.put(world.org, world.item(PERSON, n))
        await handler(wake)
        world.authority.edit(world.org, PERSON, "item-2", version="v2", canonical_line="line 2 v2")
        world.authority.erase(world.org, PERSON, "item-3")
        world.authority.put(world.org, world.item(OTHER, 9))
        # out of order, twice, and one for a partition with nothing new
        for w in (wake, wake_up(world.org, OTHER), wake, wake):
            assert await handler(w) is True
        assert await world.held(PERSON) == world.live(PERSON) == {"item-1": "v1", "item-2": "v2", "item-4": "v1"}
        assert await world.held(OTHER) == world.live(OTHER)
        with for_org(world.org, job="test"):
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        assert cov.outcome is Outcome.COMPLETE

    async def test_t5_a_compacted_feed_falls_back_to_a_full_pass(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.put(world.org, world.item(PERSON, 2))
        world.authority.erase(world.org, PERSON, "item-1")
        world.authority.feed_from[(world.org, PERSON)] = 99
        await world.run(world.projector().catch_up(world.org, PERSON))
        assert await world.held(PERSON) == {"item-2": "v1"}

    async def test_t5_a_half_built_generation_is_incomplete_not_none(self, world: World) -> None:
        for n in range(1, 4):
            world.authority.put(world.org, world.item(PERSON, n))
        await world.run(world.projector().catch_up(world.org, PERSON))
        head = world.authority.head(world.org, PERSON)
        with for_org(world.org, job="test"):
            assert (await world.index.coverage(world.org, PERSON, head)).outcome is Outcome.COMPLETE
            # a model change drops the projection and moves its epoch (an admin job, outside any org)
            await spawn_detached(world.registry.recreate_records_collections(DIM, embedding_model=MODEL))
            cov = await world.index.coverage(world.org, PERSON, head)
        assert (cov.outcome, cov.reason) == (Outcome.INCOMPLETE, "index_rebuilding")

        # a rebuild that dies half way leaves the partition incomplete
        async def die() -> None:
            raise _Crash

        world.embedder.before_embed = die
        with pytest.raises(_Crash):
            await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            assert (await world.index.coverage(world.org, PERSON, head)).reason == "index_rebuilding"
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            assert (await world.index.coverage(world.org, PERSON, head)).outcome is Outcome.COMPLETE
            # a change not yet projected: lagging, never complete
            assert (await world.index.coverage(world.org, PERSON, head + 1)).reason == "index_lagging"
        assert await world.held(PERSON) == world.live(PERSON)

    # -- T-5b -----------------------------------------------------------------------------------------------

    async def test_t5b_an_orphan_from_a_kill_between_write_and_verify_is_gone_within_one_period(self, world: World) -> None:
        await self._orphan_after_crash(world)
        world.clock[0] += 3600.0
        with for_org(world.org, job="test"):
            await world.projector().reconcile_due(world.org)
        assert await world.held(PERSON) == world.live(PERSON)
        assert "item-3" not in await world.held(PERSON)

    async def test_t5b_negative_control_without_reconciliation_the_orphan_stays(self, world: World) -> None:
        await self._orphan_after_crash(world)
        assert "item-3" in await world.held(PERSON), "the oracle must catch a projector with no periodic pass"

    async def _orphan_after_crash(self, world: World) -> None:
        for n in (1, 2):
            world.authority.put(world.org, world.item(PERSON, n))
        for _ in range(2):  # two clean passes first
            await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.put(world.org, world.item(PERSON, 3))
        with pytest.raises(_Crash):
            await world.run(world.projector(_CrashBeforeVerify).catch_up(world.org, PERSON))
        # erased while nothing was left to verify it, with no wake-up after
        world.authority.items[(world.org, PERSON)].pop("item-3")
        assert "item-3" in await world.held(PERSON)

    async def test_t5b_an_erased_owner_with_a_write_in_flight_is_removed_by_the_owner_sweep(self, world: World) -> None:
        await self._owner_erased_mid_write(world)
        # The round itself: OTHER's full pass is not due (it just ran), so only the sweep can remove it.
        with for_org(world.org, job="test"):
            result = await world.projector().reconcile_due(world.org)
        assert result.swept == 1
        assert await world.held(OTHER) == {}
        assert await world.held(PERSON) == world.live(PERSON)

    async def test_t5b_negative_control_without_the_sweep_the_erased_owner_stays(self, world: World) -> None:
        await self._owner_erased_mid_write(world)
        with for_org(world.org, job="test"):
            await world.projector(_NoSweep).reconcile_due(world.org)  # the same round, the sweep alone disabled
        assert await world.held(OTHER) != {}, "the oracle must catch a projector with no owner sweep"

    async def _owner_erased_mid_write(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        for n in (5, 6):
            world.authority.put(world.org, world.item(OTHER, n))
        await world.run(world.projector().catch_up(world.org, PERSON))

        async def erase_owner() -> None:
            world.authority.erase_owner(world.org, OTHER)

        # The owner is erased after the projector's read; its write lands and nothing verifies it (the process died).
        world.embedder.before_embed = erase_owner
        await world.run(world.projector(_NoVerify).catch_up(world.org, OTHER))
        assert await world.held(OTHER) != {}

    # -- races, empty partitions, isolation, monotonic watermarks ----------------------------

    async def test_q1_a_reconcile_racing_a_catch_up_never_deletes_a_newer_item_or_reports_a_false_complete(self, world: World) -> None:
        """The reconcile lists the partition before item-2 exists and reads the index after a catch-up wrote item-2."""
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        listed, resume_r, r_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        index = world.index
        real_indexed = index.indexed

        async def gated_indexed(org, partition):  # noqa: ANN202
            listed.set()
            await resume_r.wait()
            return await real_indexed(org, partition)

        index.indexed = gated_indexed  # type: ignore[method-assign]

        async def reconcile() -> None:
            try:
                await world.run(world.projector().reconcile(world.org, PERSON))
            finally:
                r_done.set()

        r_task = asyncio.create_task(reconcile())
        await listed.wait()
        index.indexed = real_indexed  # type: ignore[method-assign]
        world.authority.put(world.org, world.item(PERSON, 2))
        base_reads = world.authority.reads

        async def at_verify(n: int) -> None:
            if n == base_reads + 2:  # the catch-up's verify read: the reconcile runs to its end first
                resume_r.set()
                await r_done.wait()

        world.authority.on_read = at_verify
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.on_read = None
        await r_task
        with for_org(world.org, job="test"):
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        held = await world.held(PERSON)
        assert held == world.live(PERSON), f"a live item missing from the index: held={held} coverage={cov}"
        assert cov.outcome is Outcome.COMPLETE

    async def test_q1_a_reconcile_never_deletes_an_item_written_after_its_listing(self, world: World) -> None:
        """Without any later check by the writer: the reconcile itself re-reads the authority before it deletes."""
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        index, real_indexed = world.index, world.index.indexed

        async def write_meanwhile(org, partition):  # noqa: ANN202
            index.indexed = real_indexed  # type: ignore[method-assign]
            world.authority.put(world.org, world.item(PERSON, 2))
            await world.projector().project(world.org, PERSON, ["item-2"], await world.index.fence())
            return await real_indexed(org, partition)

        index.indexed = write_meanwhile  # type: ignore[method-assign]
        await world.run(world.projector().reconcile(world.org, PERSON))
        assert await world.held(PERSON) == world.live(PERSON) == {"item-1": "v1", "item-2": "v1"}

    async def test_q1_a_write_removed_after_its_verify_is_written_again_before_the_pass_completes(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        base = world.authority.reads

        async def remove_after_verify(n: int) -> None:
            if n == base + 2:  # the verify read: another pass removed the point before the index check
                with for_org(world.org, job="test"):
                    await world.index.delete_items(world.org, PERSON, ["item-1"])

        world.authority.on_read = remove_after_verify
        result = await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.on_read = None
        assert result.complete is True
        assert await world.held(PERSON) == {"item-1": "v1"}

    async def test_q1_a_write_that_never_lands_leaves_the_pass_incomplete(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.put(world.org, world.item(PERSON, 2))
        base = world.authority.reads

        async def keep_removing(n: int) -> None:
            if n > base and (n - base) % 2 == 0:  # every verify read: another pass removed the point before the index check
                with for_org(world.org, job="test"):
                    await world.index.delete_items(world.org, PERSON, ["item-2"])

        world.authority.on_read = keep_removing
        result = await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.on_read = None
        assert result.complete is False
        with for_org(world.org, job="test"):
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        assert cov.reason == "index_lagging"

    async def test_q1_a_reset_during_a_reconcile_never_deletes_the_new_epochs_points(self, world: World) -> None:
        for n in (1, 2):
            world.authority.put(world.org, world.item(PERSON, n))
        await world.run(world.projector().catch_up(world.org, PERSON))
        real_list = world.authority.list_partition
        fired = []

        async def reset_meanwhile(org, partition, cursor, limit):  # noqa: ANN202
            page = await real_list(org, partition, cursor, limit)
            if not fired:
                fired.append(True)
                await world.epochs.begin_reset(world.index.collection)   # a reset (its drop failed: the points stay)
                world.authority.list_partition = real_list  # type: ignore[method-assign]
                await world.projector().catch_up(world.org, PERSON)       # a pass under the new epoch
            return page

        world.authority.list_partition = reset_meanwhile  # type: ignore[method-assign]
        world.clock[0] += 1.0
        result = await world.run(world.projector().reconcile(world.org, PERSON))
        world.authority.list_partition = real_list  # type: ignore[method-assign]
        assert result.complete is False
        current = await world.epochs.current(world.index.collection)
        with for_org(world.org, job="test"):
            held = await world.index.indexed(world.org, PERSON)
        assert {h.item_id for h in held if h.epoch == current} == {"item-1", "item-2"}

    async def test_r2_one_orgs_model_change_removes_only_that_orgs_memory_and_keeps_the_collection(self, world: World) -> None:
        """A model that belongs to one org (a space per org): its memory goes by filter, with its watermarks; other orgs keep theirs."""
        from app.modules.memory_index.model_change import reset_for_model_change

        a, b = world.org, uuid.uuid4().hex[:24]
        for org in (a, b):
            world.org = org
            for p in (PERSON, TEAM_SAME_ID):
                world.authority.put(org, world.item(p, 1))
                await world.run(world.projector().catch_up(org, p))
        epoch = await world.epochs.current(world.index.collection)
        with for_org(a, job="test"):
            await reset_for_model_change(world.index, world.registry, a, org_scoped=True)
        assert await world.epochs.current(world.index.collection) == epoch
        assert world.index.collection in {m.name for m in await world.registry.list_managed_collections(fresh=True)}
        world.org = a
        assert await world.held(PERSON) == {} and await world.held(TEAM_SAME_ID) == {}
        with for_org(a, job="test"):
            cov = await world.index.coverage(a, PERSON, world.authority.head(a, PERSON))
        assert cov.outcome is Outcome.INCOMPLETE
        world.org = b
        assert await world.held(PERSON) == {"item-1": "v1"} and await world.held(TEAM_SAME_ID) == {"item-1": "v1"}
        with for_org(b, job="test"):
            assert (await world.index.coverage(b, PERSON, world.authority.head(b, PERSON))).outcome is Outcome.COMPLETE
        world.org = a
        with for_org(a, job="test"):
            await world.projector().reconcile_due(a)
        assert await world.held(PERSON) == world.live(PERSON)

    async def test_r3_an_item_written_again_while_the_reconcile_deletes_it_is_projected_back(self, world: World) -> None:
        """The orphan delete is not tied to the read before it: an item re-created in between is read again and projected."""
        world.authority.put(world.org, world.item(PERSON, 1))
        world.authority.put(world.org, world.item(PERSON, 2))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.items[(world.org, PERSON)].pop("item-2")    # gone from the listing and from the first fresh read
        real_delete = world.index.delete_items
        recreated = []

        async def delete_then_recreate(org, partition, ids):  # noqa: ANN202
            await real_delete(org, partition, ids)
            if "item-2" in ids and not recreated:
                recreated.append(True)
                world.authority.put(world.org, world.item(PERSON, 2, version="v2"))   # a catch-up re-creates it meanwhile

        world.index.delete_items = delete_then_recreate  # type: ignore[method-assign]
        result = await world.run(world.projector().reconcile(world.org, PERSON))
        world.index.delete_items = real_delete  # type: ignore[method-assign]
        assert result.complete is True
        assert await world.held(PERSON) == world.live(PERSON) == {"item-1": "v1", "item-2": "v2"}

    async def test_r3_an_old_reconcile_never_deletes_the_points_of_an_epoch_made_after_it_began(self, world: World) -> None:
        for n in (1, 2):
            world.authority.put(world.org, world.item(PERSON, n))
        await world.run(world.projector().catch_up(world.org, PERSON))
        real = world.index.delete_epochs
        fired = []

        async def reset_then_delete(org, partition, epochs):  # noqa: ANN202
            if not fired:  # a reset and a full pass under the new epoch land between the epoch check and the delete
                fired.append(True)
                await world.epochs.begin_reset(world.index.collection)
                world.index.delete_epochs = real  # type: ignore[method-assign]
                await world.projector().catch_up(world.org, PERSON)
            await real(org, partition, epochs)

        world.index.delete_epochs = reset_then_delete  # type: ignore[method-assign]
        world.clock[0] += 1.0
        await world.run(world.projector().reconcile(world.org, PERSON))
        world.index.delete_epochs = real  # type: ignore[method-assign]
        current = await world.epochs.current(world.index.collection)
        with for_org(world.org, job="test"):
            held = await world.index.indexed(world.org, PERSON)
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        assert {h.item_id for h in held if h.epoch == current} == {"item-1", "item-2"}
        assert cov.outcome is Outcome.COMPLETE

    async def test_r3_an_item_erased_during_the_landing_rewrite_is_not_kept(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        base = world.authority.reads

        async def remove_point(n: int) -> None:
            if n == base + 2:  # the index check finds the point removed by another pass
                with for_org(world.org, job="test"):
                    await world.index.delete_items(world.org, PERSON, ["item-1"])

                async def erase_during_rewrite() -> None:
                    world.authority.erase(world.org, PERSON, "item-1")

                world.embedder.before_embed = erase_during_rewrite

        world.authority.on_read = remove_point
        result = await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.on_read = None
        assert await world.held(PERSON) == {}           # the rewrite of an item erased during its embed is not kept
        assert result.complete is True                   # and the pass settled on the erasure

    async def test_r3_a_pass_in_flight_across_an_org_reset_cannot_vouch_for_the_emptied_partition(self, world: World) -> None:
        from app.modules.memory_index.model_change import reset_for_model_change

        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.put(world.org, world.item(PERSON, 2))

        async def reset_meanwhile() -> None:  # the reset lands while this catch-up embeds; the catch-up then advances
            with for_org(world.org, job="test"):
                await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)

        world.embedder.before_embed = reset_meanwhile
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        assert cov.outcome is Outcome.INCOMPLETE
        with for_org(world.org, job="test"):
            await world.projector().reconcile_due(world.org)
            assert (await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))).outcome is Outcome.COMPLETE
        assert await world.held(PERSON) == world.live(PERSON)

    async def test_r7_a_pass_an_org_reset_overtook_during_its_embed_writes_nothing(self, world: World) -> None:
        """The reset deleted the org's points so that its space can take the new model: a point of the outgoing model written
        after it would hold the space. The pass reads the org's generation again after the embed and stops."""
        from app.modules.memory_index.model_change import reset_for_model_change

        world.authority.put(world.org, world.item(PERSON, 1))

        async def reset_meanwhile() -> None:
            with for_org(world.org, job="test"):
                await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)

        world.embedder.before_embed = reset_meanwhile
        result = await world.run(world.projector().catch_up(world.org, PERSON))
        assert result.complete is False
        assert await world.held(PERSON) == {}            # nothing the overtaken pass embedded was written
        with for_org(world.org, job="test"):
            await world.projector().reconcile_due(world.org)
        assert await world.held(PERSON) == world.live(PERSON) == {"item-1": "v1"}    # the next round refills the org

    async def test_r7_negative_control_without_the_check_the_overtaken_pass_writes(self, world: World) -> None:
        from app.modules.memory_index.model_change import reset_for_model_change

        world.authority.put(world.org, world.item(PERSON, 1))

        async def reset_meanwhile() -> None:
            with for_org(world.org, job="test"):
                await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)

        async def never(org_id: str, generation: int) -> bool:
            return False

        world.index.reset_since = never  # type: ignore[method-assign]
        world.embedder.before_embed = reset_meanwhile
        await world.run(world.projector().catch_up(world.org, PERSON))
        assert await world.held(PERSON) == {"item-1": "v1"}    # the outgoing generation's point landed after the reset

    async def test_r3_incremental_catch_ups_never_postpone_the_full_pass(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.items[(world.org, PERSON)].pop("item-1")  # an orphan no change feed will name
        for n in range(2, 6):  # a catch-up every half period
            world.clock[0] += 1800.0
            world.authority.put(world.org, world.item(PERSON, n))
            await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.projector().reconcile_due(world.org)
        assert "item-1" not in await world.held(PERSON)

    async def test_r3_a_listing_that_loses_an_earlier_item_between_pages_skips_no_survivor(self, world: World) -> None:
        for n in range(1, 8):
            world.authority.put(world.org, world.item(PERSON, n))
        real_list = world.authority.list_partition

        async def small_pages(org, partition, cursor, limit):  # noqa: ANN202
            page = await real_list(org, partition, cursor, 2)
            if cursor is None:
                world.authority.items[(org, partition)].pop("item-1")   # deleted after the first page was read
            return page

        world.authority.list_partition = small_pages  # type: ignore[method-assign]
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.list_partition = real_list  # type: ignore[method-assign]
        assert set(await world.held(PERSON)) >= set(world.live(PERSON))

    async def test_q2_an_orphan_in_a_partition_left_with_no_live_item_is_reconciled(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        world.authority.put(world.org, world.item(OTHER, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        await world.run(world.projector().catch_up(world.org, OTHER))
        world.authority.items[(world.org, PERSON)].pop("item-1")  # the last item, erased; its verify never ran
        world.clock[0] += 3600.0
        with for_org(world.org, job="test"):
            await world.projector().reconcile_due(world.org)
        assert await world.held(PERSON) == {}
        assert await world.held(OTHER) == {"item-1": "v1"}

    async def test_q3_one_failing_partition_neither_stops_the_others_nor_the_owner_sweep(self, world: World) -> None:
        bad = PartitionKey("person", "a-first")  # walked first
        for p in (bad, PERSON, OTHER):
            world.authority.put(world.org, world.item(p, 1))
            await world.run(world.projector().catch_up(world.org, p))
        world.authority.erase_owner(world.org, OTHER)
        world.authority.items[(world.org, PERSON)].pop("item-1")  # an orphan the pass must remove
        world.authority.put(world.org, world.item(PERSON, 2))
        real_read = world.authority.read

        async def read(org, partition, ids):  # noqa: ANN202
            if partition == bad:
                raise RuntimeError("this partition keeps failing")
            return await real_read(org, partition, ids)

        world.authority.read = read  # type: ignore[method-assign]
        world.authority.put(world.org, world.item(bad, 2))
        with for_org(world.org, job="test"):  # bad and PERSON due; OTHER's full pass is not, so only the sweep removes it
            for p in (bad, PERSON):
                await world.watermarks.forget(world.index.collection, world.org, p)
            result = await world.projector().reconcile_due(world.org)
        assert (result.failed, result.swept) == (1, 1)
        assert await world.held(OTHER) == {}
        assert await world.held(PERSON) == world.live(PERSON) == {"item-2": "v1"}

    async def test_r4_a_pass_that_commits_while_a_reset_deletes_cannot_vouch_for_the_emptied_partition(self, world: World) -> None:
        """The pass read the generation after the reset's first bump; the deletes land between its index check and its commit."""
        from app.modules.memory_index.model_change import reset_for_model_change

        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.put(world.org, world.item(PERSON, 2))
        real_advance = world.watermarks.advance
        index = world.index
        real_bump = index.begin_reset
        bumps: list[int] = []

        async def bump(org_id: str) -> int:
            n = await real_bump(org_id)
            bumps.append(n)
            if len(bumps) == 1:  # the reset has begun: a pass starts now, reading the in-progress generation
                index.begin_reset = real_bump  # type: ignore[method-assign]

                async def advance_after_the_deletes(collection, org, partition, mark, *, full):  # noqa: ANN202
                    await world.index.delete_partition(org, partition)    # the reset's delete, between check and commit
                    return await real_advance(collection, org, partition, mark, full=full)

                world.watermarks.advance = advance_after_the_deletes  # type: ignore[method-assign]
                await world.projector().catch_up(world.org, PERSON)
                world.watermarks.advance = real_advance  # type: ignore[method-assign]
            return n

        index.begin_reset = bump  # type: ignore[method-assign]
        with for_org(world.org, job="test"):
            await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        index.begin_reset = real_bump  # type: ignore[method-assign]
        assert await world.held(PERSON) == {}
        assert cov.outcome is Outcome.INCOMPLETE

    async def test_r5_a_reset_whose_delete_fails_still_closes_the_generation(self, world: World) -> None:
        """One partition's delete raises after another's points are gone. The reset still finishes (its generation moves on), so a
        pass that read the in-progress generation cannot certify the emptied partition, and the reconciler can refill the org."""
        from app.modules.memory_index.model_change import reset_for_model_change
        from app.modules.memory_index.watermarks import Watermark

        for p in (PERSON, OTHER):
            world.authority.put(world.org, world.item(p, 1))
            await world.run(world.projector().catch_up(world.org, p))
        index = world.index
        real_delete = index.delete_partition
        generations: list[int] = []

        async def delete_partition(org_id, partition, *, model_change=False):  # noqa: ANN202
            assert model_change  # the reset deletes through the store's model-change delete
            if partition == OTHER:
                raise RuntimeError("this partition's watermark cannot be deleted")
            generations.append(await index.generation(org_id))  # what a pass starting now reads
            await real_delete(org_id, partition, model_change=model_change)

        index.delete_partition = delete_partition  # type: ignore[method-assign]
        with for_org(world.org, job="test"), pytest.raises(RuntimeError):
            await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)
        index.delete_partition = real_delete  # type: ignore[method-assign]
        epoch = await world.epochs.current(world.index.collection)
        head = world.authority.head(world.org, PERSON)
        with for_org(world.org, job="test"):
            # a pass that read the generation during the reset commits now: refused
            late = Watermark(epoch, head, int(world.clock[0] * 1000), generations[0])
            assert await world.watermarks.advance(world.index.collection, world.org, PERSON, late, full=True) is False
            assert (await index.coverage(world.org, PERSON, head)).outcome is Outcome.INCOMPLETE
            await world.projector().reconcile_due(world.org)  # the org is not stuck: the next round refills it
            assert (await index.coverage(world.org, PERSON, head)).outcome is Outcome.COMPLETE
        assert await world.held(PERSON) == world.live(PERSON)

    async def test_r6_a_reset_whose_closing_bump_fails_keeps_the_org_incomplete(self, world: World) -> None:
        """The closing bump cannot be written: the reset stays marked in progress, so no pass can commit and no read is complete."""
        from app.modules.memory_index.model_change import reset_for_model_change

        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        real_finish = world.watermarks.finish_reset

        async def cannot_finish(collection, org_id):  # noqa: ANN202
            raise RuntimeError("the store refused the write")

        world.watermarks.finish_reset = cannot_finish  # type: ignore[method-assign]
        with for_org(world.org, job="test"), pytest.raises(RuntimeError):
            await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)
        world.authority.put(world.org, world.item(PERSON, 2))
        result = await world.run(world.projector().catch_up(world.org, PERSON))   # a pass during the stuck reset
        with for_org(world.org, job="test"):
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        assert result.complete is False and cov.outcome is Outcome.INCOMPLETE
        world.watermarks.finish_reset = real_finish  # type: ignore[method-assign]
        with for_org(world.org, job="test"):   # the retried reset (the admin's retry of the model change) completes it
            await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)
            await world.projector().reconcile_due(world.org)
            assert (await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))).outcome is Outcome.COMPLETE

    async def test_r4_an_empty_change_feed_still_moves_the_watermark(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.seq[(world.org, PERSON)] += 1  # the partition moved on with nothing for this index (a no-op change)
        result = await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        assert result.complete is True and cov.outcome is Outcome.COMPLETE

    async def test_r4_a_point_written_under_an_older_generation_is_rewritten_by_the_next_full_pass(self, world: World) -> None:
        from app.modules.memory_index.model_change import reset_for_model_change

        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)
            # a pass that began before the reset lands its write afterwards, under the old generation
            vectors = await world.embedder.embed(["line", "1 v1"])  # one per span
            await world.index.upsert(world.org, [world.item(PERSON, 1)], vectors, await world.index.fence(), MODEL, 0)
            await world.projector().reconcile_due(world.org)
            held = await world.index.indexed(world.org, PERSON)
            generation = await world.index.generation(world.org)
        assert [(h.item_id, h.generation) for h in held] == [("item-1", generation)] and generation > 0

    async def test_r4_an_incomplete_pass_is_not_counted_as_reconciled(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        versions = iter(f"v{n}" for n in range(2, 20))

        async def keep_moving() -> None:
            v = next(versions)
            world.authority.edit(world.org, PERSON, "item-1", version=v, canonical_line=f"line 1 {v}")
            world.embedder.before_embed = keep_moving

        world.embedder.before_embed = keep_moving
        with for_org(world.org, job="test"):
            result = await world.projector().reconcile_due(world.org)
        world.embedder.before_embed = None
        assert (result.reconciled, result.incomplete) == (0, 1)

    async def test_r4_one_partition_the_sweep_cannot_delete_does_not_keep_the_others(self, world: World) -> None:
        first, second = PartitionKey("person", "a-gone"), PartitionKey("person", "b-gone")
        for p in (first, second):
            world.authority.put(world.org, world.item(p, 1))
            await world.run(world.projector().catch_up(world.org, p))
            world.authority.erase_owner(world.org, p)
        real = world.index.delete_partition

        async def delete_partition(org_id, partition):  # noqa: ANN202
            if partition == first:
                raise RuntimeError("this partition's watermark cannot be deleted")
            await real(org_id, partition)

        world.index.delete_partition = delete_partition  # type: ignore[method-assign]
        with for_org(world.org, job="test"):
            result = await world.projector().reconcile_due(world.org)
        world.index.delete_partition = real  # type: ignore[method-assign]
        assert (result.swept, result.sweep_failed) == (1, 1)
        world_org_held = await world.held(second)
        assert world_org_held == {} and await world.held(first) != {}

    async def test_q4_the_watermark_never_goes_back_after_overlapping_catch_ups(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        world.authority.put(world.org, world.item(PERSON, 2))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.edit(world.org, PERSON, "item-1", version="v2", canonical_line="line 1 v2")

        async def meanwhile() -> None:  # a second catch-up handles a later tombstone while the first one embeds
            world.authority.erase(world.org, PERSON, "item-1")
            await world.run(world.projector().catch_up(world.org, PERSON))

        world.embedder.before_embed = meanwhile
        await world.run(world.projector().catch_up(world.org, PERSON))
        assert await world.held(PERSON) == world.live(PERSON) == {"item-2": "v1"}
        with for_org(world.org, job="test"):
            cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))
        assert cov.outcome is Outcome.COMPLETE

    async def test_q6_a_vector_search_filters_on_the_item_kind(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1, kind="part"))
        world.authority.put(world.org, world.item(PERSON, 2, kind="kept"))
        await world.run(world.projector().catch_up(world.org, PERSON))
        [q] = await world.embedder.embed(["line 1 v1"])
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
            flt = await world.service.filter_collection(must={
                "metadata.orgId": world.org, "metadata.partitionKey": str(PERSON), "metadata.itemKind": "kept"})
            [hits] = await world.service.query_nearest_points(world.index.collection, [HybridSearchRequest(dense_query=q, filter=flt, limit=10)])
        assert {h.payload["metadata"]["itemId"] for h in hits} == {"item-2"}

    async def test_q7_same_owner_id_in_another_partition_kind_and_another_org_is_never_touched(self, world: World) -> None:
        """person:u1 and team:u1 share the owner id: only the partition key tells them apart (kills a filter without it)."""
        a, b = world.org, uuid.uuid4().hex[:24]
        for org in (a, b):
            world.org = org
            for p in (PERSON, TEAM_SAME_ID):
                for n in (1, 2):
                    world.authority.put(org, world.item(p, n))
                await world.run(world.projector().catch_up(org, p))
        world.org = a
        [q] = await world.embedder.embed(["line 1 v1"])
        with for_org(a, job="test"):
            await world.service.make_searchable(world.index.collection)
            await world.index.delete_items(a, PERSON, ["item-1"])
            await world.index.set_scope(a, PERSON, "chat-0", "project:moved")
            flt = await world.service.filter_collection(must={"metadata.orgId": a, "metadata.scope": "project:moved"})
            moved = await world.service.scroll(world.index.collection, flt, 50, with_payload=["metadata.partitionKey"])
            await world.index.delete_epochs(a, PERSON, [await world.epochs.current(world.index.collection)])
            [hits] = await world.service.query_nearest_points(world.index.collection, [HybridSearchRequest(
                dense_query=q, filter=await world.service.filter_collection(must={"metadata.orgId": a, "metadata.partitionKey": str(TEAM_SAME_ID)}),
                limit=10)])
        assert {p.payload["metadata"]["partitionKey"] for p in moved.points} == {str(PERSON)}
        assert {h.payload["metadata"]["partitionKey"] for h in hits} == {str(TEAM_SAME_ID)}
        assert await world.held(PERSON) == {}
        assert await world.held(TEAM_SAME_ID) == {"item-1": "v1", "item-2": "v1"}
        with for_org(a, job="test"):
            await world.index.delete_partition(a, TEAM_SAME_ID)
            assert await world.index.partitions_held(a) == set()
        world.org = b
        assert await world.held(PERSON) == {"item-1": "v1", "item-2": "v1"}
        assert await world.held(TEAM_SAME_ID) == {"item-1": "v1", "item-2": "v1"}

    async def test_q7_a_reconcile_removes_points_of_an_epoch_that_is_not_current(self, world: World) -> None:
        """A reset whose drop did not happen (a store that failed it) leaves the old epoch's points: the pass removes them."""
        for n in (1, 2):
            world.authority.put(world.org, world.item(PERSON, n))
        await world.run(world.projector().catch_up(world.org, PERSON))
        await world.epochs.begin_reset(world.index.collection)
        await world.run(world.projector().catch_up(world.org, PERSON))  # the watermark's epoch moved: a full pass
        current = await world.epochs.current(world.index.collection)
        with for_org(world.org, job="test"):
            held = await world.index.indexed(world.org, PERSON)
        assert sorted(h.item_id for h in held) == ["item-1", "item-2"]
        assert {h.epoch for h in held} == {current}

    async def test_q7_an_unsettled_pass_does_not_move_the_watermark(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        world.authority.put(world.org, world.item(PERSON, 2))
        before = world.authority.head(world.org, PERSON)
        edits = iter(f"v{n}" for n in range(2, 12))

        async def keep_moving() -> None:  # the item changes during every write of the pass
            version = next(edits, None)
            if version:
                world.authority.edit(world.org, PERSON, "item-2", version=version, canonical_line=f"line 2 {version}")
                world.embedder.before_embed = keep_moving

        world.embedder.before_embed = keep_moving
        result = await world.run(world.projector().catch_up(world.org, PERSON))
        world.embedder.before_embed = None
        assert result.complete is False
        with for_org(world.org, job="test"):
            mark = await world.watermarks.get(world.index.collection, world.org, PERSON)
        assert mark is not None and mark.seq < before
        # the version written is already wrong: it is not kept
        assert (await world.held(PERSON)).get("item-2") in (None, world.live(PERSON)["item-2"])
        await world.run(world.projector().catch_up(world.org, PERSON))
        assert await world.held(PERSON) == world.live(PERSON)

    async def test_q7_an_item_changed_during_its_embed_is_projected_again(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))

        async def edit_once() -> None:
            world.authority.edit(world.org, PERSON, "item-1", version="v2", canonical_line="line 1 v2")

        world.embedder.before_embed = edit_once
        result = await world.run(world.projector().catch_up(world.org, PERSON))
        assert result.complete is True
        assert await world.held(PERSON) == {"item-1": "v2"}

    async def test_q7_the_owner_sweep_forgets_the_swept_watermark(self, world: World) -> None:
        world.authority.put(world.org, world.item(OTHER, 1))
        await world.run(world.projector().catch_up(world.org, OTHER))
        world.authority.erase_owner(world.org, OTHER)
        with for_org(world.org, job="test"):
            assert await world.projector().sweep(world.org) == [OTHER]
            assert await world.watermarks.get(world.index.collection, world.org, OTHER) is None

    async def test_q7_a_vector_store_outage_raises_and_holds_the_watermark(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            before = await world.watermarks.get(world.index.collection, world.org, PERSON)
        world.authority.erase(world.org, PERSON, "item-1")

        async def down(*_a: object, **_k: object) -> None:
            raise ConnectionError("store down")

        saved = {n: getattr(world.service, n) for n in ("collection_exists", "delete_points", "scroll")}
        for n in saved:
            setattr(world.service, n, down)
        try:
            with pytest.raises(ConnectionError):
                await world.run(world.projector().catch_up(world.org, PERSON))
            with pytest.raises(ConnectionError):
                await world.run(world.projector().reconcile(world.org, PERSON))
        finally:
            for n, f in saved.items():
                setattr(world.service, n, f)
        with for_org(world.org, job="test"):
            assert await world.watermarks.get(world.index.collection, world.org, PERSON) == before

    # -- several points per part, each with the time the part was said -------------------------------

    async def test_ow17_a_part_has_one_point_per_span_and_reads_back_as_one_item(self, world: World) -> None:
        line = "alpha beta gamma"
        world.authority.put(world.org, world.item(PERSON, 1, canonical_line=line, spans=((0, 5), (6, 10), (0, 16))))
        world.authority.put(world.org, world.item(PERSON, 2, spans=()))  # a writer that emits one point per part
        assert (await world.run(world.projector().catch_up(world.org, PERSON))).complete
        points = await world.points(PERSON, "item-1")
        assert [(p["metadata"]["spanStart"], p["metadata"]["spanEnd"], p["page_content"]) for p in points] == [
            (0, 5, "alpha"), (0, 16, line), (6, 10, "beta")]
        assert {p["metadata"]["partId"] for p in points} == {"item-1"}
        assert {p["metadata"]["spanCount"] for p in points} == {3}
        [whole] = await world.points(PERSON, "item-2")
        assert (whole["metadata"]["spanStart"], whole["metadata"]["spanEnd"], whole["page_content"]) == (0, 9, "line 2 v1")
        assert await world.held(PERSON) == {"item-1": "v1", "item-2": "v1"}  # grouped by part
        world.clock[0] += 7200
        again = await world.run(world.projector().reconcile(world.org, PERSON))
        assert (again.complete, again.projected) == (True, 0)  # a part whose spans are all there is current

    # -- the wiring PR: passages and the point schema later slices filter on -----------------------------------

    def _passage_item(self, n: int, text: str, speaker: str, **kw: object) -> MemoryItem:
        return MemoryItem(f"item-{n}", PERSON, "part", "v1.p1", text, "personal", "active", said_at_ms=SAID_AT_MS + n,
                          spans=passages(text), speaker=speaker, **kw)  # type: ignore[arg-type]

    async def test_wire_a_long_part_is_passages_each_dated_and_marked_with_its_speaker_origin_and_part(self, world: World) -> None:
        long = "".join(f"Sentence {i} about the Pune move and the budget. " for i in range(120))
        world.authority.put(world.org, self._passage_item(1, long, "assistant"))
        world.authority.put(world.org, self._passage_item(2, "I moved to Pune in March", "user",
                                                          origins=((0, 8, "typed"), (8, 24, "pasted"))))
        assert (await world.run(world.projector().catch_up(world.org, PERSON))).complete
        points = await world.points(PERSON, "item-1")
        assert len(points) == len(passages(long)) > 1
        assert all(len(p["page_content"]) <= PASSAGE_CHARS for p in points)
        for p in points:
            m = p["metadata"]
            assert (m["speaker"], m["keyKind"], m["partId"], m["saidAt"]) == ("assistant", "passage", "item-1", SAID_AT_MS + 1)
            assert type(m["saidAt"]) is int and "origin" not in m
        [short] = await world.points(PERSON, "item-2")
        assert (short["metadata"]["speaker"], short["metadata"]["origin"]) == ("user", "mixed")
        assert await world.held(PERSON) == {"item-1": "v1.p1", "item-2": "v1.p1"}

    async def test_wire_a_filter_on_speaker_and_key_kind_finds_only_those_points(self, world: World) -> None:
        world.authority.put(world.org, self._passage_item(1, "the person said this", "user"))
        world.authority.put(world.org, self._passage_item(2, "the assistant said that", "assistant"))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
            flt = await world.service.filter_collection(must={
                "metadata.orgId": world.org, "metadata.partitionKey": str(PERSON),
                "metadata.speaker": "assistant", "metadata.keyKind": "passage"})
            page = await world.service.scroll(world.index.collection, flt, 100)
        assert {p.payload["metadata"]["itemId"] for p in page.points} == {"item-2"}

    async def test_wire_bm25_vectors_are_written_where_the_store_keeps_them(self, world: World) -> None:
        asked: list[list[str]] = []

        class StubSparse:
            async def embed_documents(self, texts: list[str]) -> list[SparseVector]:
                asked.append(list(texts))
                return [SparseVector(indices=[7, 11], values=[1.0, 0.5]) for _ in texts]

        world.authority.put(world.org, self._passage_item(1, "lexical leg words", "user"))
        projector = MemoryProjector(world.index, world.authority, world.embedder, world.watermarks, logger,
                                    clock=lambda: world.clock[0], sparse=StubSparse())
        assert (await world.run(projector.catch_up(world.org, PERSON))).complete
        keeps = world.service.get_capabilities().supports_sparse_vectors
        assert asked == ([["lexical leg words"]] if keeps else [])
        assert len(await world.points(PERSON, "item-1")) == 1

    async def test_ow17_every_point_carries_the_time_its_part_was_said_in_epoch_ms(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1, said_at_ms=SAID_AT_MS))
        await world.run(world.projector().catch_up(world.org, PERSON))
        points = await world.points(PERSON, "item-1")
        assert len(points) == 2
        for p in points:
            said = p["metadata"]["saidAt"]
            assert type(said) is int and said == SAID_AT_MS

    async def test_ow17_erasing_or_deleting_a_part_removes_every_one_of_its_points(self, world: World) -> None:
        for n in (1, 2, 3):
            world.authority.put(world.org, world.item(PERSON, n, spans=((0, 4), (5, 6), (0, 9))))
        await world.run(world.projector().catch_up(world.org, PERSON))
        assert len(await world.points(PERSON, "item-1")) == 3
        world.authority.erase(world.org, PERSON, "item-1")  # a tombstone: the catch-up deletes by filter
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.index.delete_items(world.org, PERSON, ["item-2"])  # an erasure's own delete
        assert await world.points(PERSON, "item-1") == []
        assert await world.points(PERSON, "item-2") == []
        assert len(await world.points(PERSON, "item-3")) == 3
        with for_org(world.org, job="test"):
            await world.index.delete_partition(world.org, PERSON)
        assert await world.points(PERSON, "item-3") == []

    async def test_ow17_a_part_rewritten_with_fewer_spans_keeps_no_stale_point(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1, spans=((0, 4), (5, 6), (7, 9))))
        world.authority.put(world.org, world.item(PERSON, 2, spans=((0, 4), (5, 6), (7, 9))))
        await world.run(world.projector().catch_up(world.org, PERSON))
        # A new version with fewer spans, and a new split of the same version (another splitter).
        world.authority.edit(world.org, PERSON, "item-1", version="v2", canonical_line="line 1 v2", spans=((0, 9),))
        world.authority.edit(world.org, PERSON, "item-2", spans=((0, 6),))
        assert (await world.run(world.projector().catch_up(world.org, PERSON))).complete
        assert [(p["metadata"]["spanStart"], p["metadata"]["spanEnd"], p["metadata"]["itemVersion"])
                for p in await world.points(PERSON, "item-1")] == [(0, 9, "v2")]
        assert [(p["metadata"]["spanStart"], p["metadata"]["spanEnd"]) for p in await world.points(PERSON, "item-2")] == [(0, 6)]
        world.clock[0] += 7200
        assert (await world.run(world.projector().reconcile(world.org, PERSON))).projected == 0

    async def test_ow17_another_owner_and_org_keep_their_points_when_a_part_with_spans_is_deleted(self, world: World) -> None:
        a, b = world.org, uuid.uuid4().hex[:24]
        for org in (a, b):
            world.org = org
            for p in (PERSON, TEAM_SAME_ID, OTHER):
                world.authority.put(org, world.item(p, 1))
                await world.run(world.projector().catch_up(org, p))
        world.org = a
        with for_org(a, job="test"):
            await world.index.delete_items(a, PERSON, ["item-1"])
        assert await world.points(PERSON, "item-1") == []
        for p in (TEAM_SAME_ID, OTHER):
            assert len(await world.points(p, "item-1")) == 2
        world.org = b
        for p in (PERSON, TEAM_SAME_ID, OTHER):
            assert len(await world.points(p, "item-1")) == 2

    # -- payload rules --------------------------------------------------------------------------------------

    async def test_a_conversation_move_rewrites_the_scope_by_filter(self, world: World) -> None:
        for n in range(1, 5):
            world.authority.put(world.org, world.item(PERSON, n))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.index.set_scope(world.org, PERSON, "chat-1", "project:p9")
            await world.service.make_searchable(world.index.collection)
            flt = await world.service.filter_collection(must={"metadata.orgId": world.org, "metadata.scope": "project:p9"})
            page = await world.service.scroll(world.index.collection, flt, 50, with_payload=["metadata.itemId", "metadata.recordId"])
        moved = {p.payload["metadata"]["itemId"] for p in page.points}
        assert moved == {"item-1", "item-3"}

    async def test_every_point_carries_org_partition_owner_status_and_chat_ids(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1, status="hidden"))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
            flt = await world.service.filter_collection(must={
                "metadata.orgId": world.org, "metadata.ownerId": "u1", "metadata.itemId": "item-1",
                "metadata.partitionKey": str(PERSON), "metadata.status": "hidden",
            })
            page = await world.service.scroll(world.index.collection, flt, 10)
        assert len(page.points) == 2
        epoch = await world.epochs.current(world.index.collection)
        for point in page.points:
            meta = point.payload["metadata"]
            assert (meta["recordId"], meta["blockId"], meta["itemKind"], meta["partId"]) == ("chat-1", "b1", "part", "item-1")
            assert meta["embedEpoch"] == epoch

    async def test_a_vector_search_filtered_on_partition_scope_and_status_finds_only_its_points(self, world: World) -> None:
        """The filter every memory search carries (V1.4): org, partition, scope and status, on every store's search path."""
        for n in range(1, 5):
            world.authority.put(world.org, world.item(PERSON, n, scope="project:p1" if n % 2 else "personal",
                                                      status="hidden" if n == 3 else "active"))
        world.authority.put(world.org, world.item(OTHER, 9, scope="project:p1"))  # another partition's item matching scope and status
        await world.run(world.projector().catch_up(world.org, PERSON))
        await world.run(world.projector().catch_up(world.org, OTHER))
        [query] = await world.embedder.embed(["line 1 v1"])
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
            flt = await world.service.filter_collection(must={
                "metadata.orgId": world.org, "metadata.partitionKey": str(PERSON),
                "metadata.scope": "project:p1", "metadata.status": "active",
            })
            [hits] = await world.service.query_nearest_points(
                world.index.collection, [HybridSearchRequest(dense_query=query, filter=flt, limit=10)],
            )
        # A reader groups hits by part: the item's two span points are one result.
        assert {(h.payload["metadata"]["partId"], h.payload["metadata"]["partitionKey"]) for h in hits} == {("item-1", str(PERSON))}

    async def test_another_orgs_partition_of_the_same_name_is_untouched(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        mine = world.org
        world.org = uuid.uuid4().hex[:24]
        world.authority.put(world.org, world.item(PERSON, 2))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.index.delete_partition(world.org, PERSON)
        assert await world.held(PERSON) == {}
        world.org = mine
        assert await world.held(PERSON) == {"item-1": "v1"}

    async def test_a_deleted_orgs_points_are_all_deleted_and_counted_and_no_other_orgs(self, world: World) -> None:
        mine, gone = world.org, uuid.uuid4().hex[:24]
        for org in (mine, gone):
            world.org = org
            for partition in (PERSON, OTHER):
                world.authority.put(org, world.item(partition, 1))
                await world.run(world.projector().catch_up(org, partition))

        async def left(org: str) -> int:
            with for_org(org, job="test"):
                return await count_fixed_name_points(org, world.registry, world.service)

        before = await left(mine)
        assert before == await left(gone) > 0  # counted at once, also on a store whose writes are searchable only later
        with for_org(gone, job="test"):
            await delete_filtered(logger, gone, world.registry, world.service, types=FIXED_NAME_TYPES)
        assert (await left(gone), await left(mine)) == (0, before)
        world.org = gone
        assert await world.held(PERSON) == await world.held(OTHER) == {}
        world.org = mine
        assert await world.held(PERSON) == await world.held(OTHER) == {"item-1": "v1"}

    async def test_the_collection_is_managed_as_memory(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        managed = {m.name: (m.collection_type, m.embedding_model) for m in await world.registry.list_managed_collections(fresh=True)}
        # A store with a space per org keeps the model in each org's space: the shared collection's manifest names none.
        per_org = getattr(world.service.get_capabilities(), "spaces_per_org", False) is True
        assert managed[world.index.collection] == (CollectionType.MEMORY.value, None if per_org else MODEL)



DAY_MS = 86_400_000


class MemorySearchContract:
    """The memory search scenarios (V1.4, T-9 and V1-F1): the same answers on every store."""

    @pytest.fixture
    async def world(self, vector_service: IVectorDBService):  # noqa: ANN201
        w = World(vector_service, "search")
        yield w
        await w.drop()

    @staticmethod
    async def _days(world: World, *days: int, partition: PartitionKey = PERSON) -> None:
        """One part a day: part ``n`` said on day ``days[n-1]`` after ``SAID_AT_MS``, with its own words."""
        for n, day in enumerate(days, start=1):
            world.authority.put(world.org, world.item(partition, n, canonical_line=f"note {n} about topic {n * 7}",
                                                      said_at_ms=SAID_AT_MS + day * DAY_MS))
        await world.run(world.projector().catch_up(world.org, partition))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)

    async def _search(self, world: World, query: str, *, partition: PartitionKey = PERSON, seq: int | None = None, **kw: object):  # noqa: ANN202
        head = world.authority.head(world.org, partition) if seq is None else seq
        with for_org(world.org, job="test"):
            return await MemorySearch(world.index, world.embedder, logger, world.sparse).search(  # type: ignore[arg-type]
                world.org, partition, query, authority_seq=head, **kw)  # type: ignore[arg-type]

    async def test_v14_the_range_filter_is_closed_open_on_the_said_time(self, world: World) -> None:
        await self._days(world, 0, 1, 2, 3)
        start, end = SAID_AT_MS + 1 * DAY_MS, SAID_AT_MS + 3 * DAY_MS  # part 2 said exactly at start, part 4 exactly at end
        with for_org(world.org, job="test"):
            flt = await world.service.filter_collection(
                must={"metadata.orgId": world.org, "metadata.partitionKey": str(PERSON)}, ranges={"metadata.saidAt": (start, end)})
            page = await world.service.scroll(world.index.collection, flt, 100)
            open_end = await world.service.filter_collection(
                must={"metadata.orgId": world.org, "metadata.partitionKey": str(PERSON)}, ranges={"metadata.saidAt": (start, None)})
            later = await world.service.scroll(world.index.collection, open_end, 100)
        assert {p.payload["metadata"]["itemId"] for p in page.points} == {"item-2", "item-3"}
        assert {p.payload["metadata"]["itemId"] for p in later.points} == {"item-2", "item-3", "item-4"}

    async def test_v14_one_hit_per_part_and_the_exact_words_rank_first(self, world: World) -> None:
        await self._days(world, 0, 1, 2)
        # The stub embedder hashes text: the words of one span are the only query that is certainly nearest it.
        answer = await self._search(world, "2 about topic 14", limit=5)
        assert answer.outcome is SearchOutcome.RESULTS and answer.reasons == ()
        ids = [f.hit.part_id for f in answer.items]
        assert ids[0] == "item-2" and sorted(ids) == ["item-1", "item-2", "item-3"]
        first = answer.items[0].hit
        assert (first.span, first.text, first.said_at_ms) == ((5, 21), "2 about topic 14", SAID_AT_MS + 1 * DAY_MS)

    async def test_b1_a_word_only_one_part_holds_ranks_it_first_by_the_lexical_leg(self, world: World) -> None:
        """BM25 over the stored words (sparse vectors on Qdrant and pgvector, the text on OpenSearch and Redis): the stub
        embedder's dense order knows nothing of words, so only the lexical leg can put the part that says it first."""
        await self._days(world, 0, 1, 2)
        world.authority.put(world.org, world.item(PERSON, 4, canonical_line="the zebra crossing near the office",
                                                  said_at_ms=SAID_AT_MS + 3 * DAY_MS, spans=()))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
        answer = await self._search(world, "zebra", limit=4)
        assert answer.outcome is SearchOutcome.RESULTS and answer.reasons == ()
        assert answer.items[0].hit.part_id == "item-4"

    async def test_b1_a_search_for_the_person_s_own_words_never_returns_an_answer(self, world: World) -> None:
        """The packet searches for the person's words only: answers, however near, never take its places."""
        world.authority.put(world.org, world.item(PERSON, 1, canonical_line="the zebra crossing near the office",
                                                  speaker="assistant", spans=()))
        world.authority.put(world.org, world.item(PERSON, 2, canonical_line="a zebra in my notes", speaker="user", spans=()))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
        both = await self._search(world, "the zebra crossing near the office", limit=4)
        assert sorted(f.hit.part_id for f in both.items) == ["item-1", "item-2"]
        mine = await self._search(world, "the zebra crossing near the office", limit=4, speakers=("user",))
        assert mine.outcome is SearchOutcome.RESULTS and [f.hit.part_id for f in mine.items] == ["item-2"]

    async def test_b1_a_query_that_cannot_be_embedded_is_answered_by_the_lexical_leg_and_says_so(self, world: World) -> None:
        await self._days(world, 0)
        world.authority.put(world.org, world.item(PERSON, 2, canonical_line="the zebra crossing near the office",
                                                  said_at_ms=SAID_AT_MS + DAY_MS, spans=()))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)

        async def down() -> None:
            raise _Crash("embedder down")

        world.embedder.before_embed = down
        answer = await self._search(world, "zebra", limit=4)
        assert answer.outcome is SearchOutcome.RESULTS and answer.reasons == ("dense_unavailable",)
        assert [f.hit.part_id for f in answer.items] == ["item-2"]

    async def test_v14_a_time_filter_puts_its_period_first_and_never_empties_a_result(self, world: World) -> None:
        await self._days(world, 0, 10, 20, 30)
        period = SaidRange(SAID_AT_MS + 9 * DAY_MS, SAID_AT_MS + 21 * DAY_MS)
        answer = await self._search(world, "topic", limit=4, said=period)
        inside = [f.hit.part_id for f in answer.items if not f.outside_period]
        outside = [f.hit.part_id for f in answer.items if f.outside_period]
        assert sorted(inside) == ["item-2", "item-3"] and sorted(outside) == ["item-1", "item-4"]
        assert [f.outside_period for f in answer.items] == [False, False, True, True]
        # a period nothing was said in: the nearest parts still come back, every one marked
        empty = SaidRange(SAID_AT_MS + 100 * DAY_MS, SAID_AT_MS + 101 * DAY_MS)
        answer = await self._search(world, "topic", limit=2, said=empty)
        assert answer.outcome is SearchOutcome.RESULTS and len(answer.items) == 2 and all(f.outside_period for f in answer.items)

    async def test_b2_recall_s_search_keeps_to_the_person_s_words_inside_and_outside_the_period(self, world: World) -> None:
        """``recall_memories`` asks for 50 candidates of the person's own words in a period: an answer never takes a place,
        not inside the period nor among the nearest parts outside it that fill a short result."""
        for n, (day, speaker) in enumerate([(0, "user"), (10, "assistant"), (11, "user"), (30, "assistant"), (31, "user")], 1):
            world.authority.put(world.org, world.item(PERSON, n, canonical_line=f"the offsite venue, note {n}",
                                                      said_at_ms=SAID_AT_MS + day * DAY_MS, speaker=speaker, spans=()))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
        period = SaidRange(SAID_AT_MS + 9 * DAY_MS, SAID_AT_MS + 21 * DAY_MS)
        answer = await self._search(world, "the offsite venue", limit=50, said=period, speakers=("user",))
        assert answer.outcome is SearchOutcome.RESULTS and answer.reasons == ()
        assert [(f.hit.part_id, f.outside_period) for f in answer.items][:1] == [("item-3", False)]
        assert sorted(f.hit.part_id for f in answer.items if f.outside_period) == ["item-1", "item-5"]
        assert {f.hit.speaker for f in answer.items} == {"user"}

    async def test_v14_none_only_once_the_index_has_caught_up(self, world: World) -> None:
        answer = await self._search(world, "anything", seq=0)
        assert (answer.outcome, answer.reasons, answer.items) == (SearchOutcome.NONE, (), ())
        world.authority.put(world.org, world.item(PERSON, 1))  # said, not yet projected
        answer = await self._search(world, "anything")
        assert (answer.outcome, answer.reasons) == (SearchOutcome.INCOMPLETE, ("index_lagging",))

    async def test_v14_lagging_results_say_so(self, world: World) -> None:
        await self._days(world, 0)
        answer = await self._search(world, "note 1", seq=world.authority.head(world.org, PERSON) + 1)
        assert answer.outcome is SearchOutcome.RESULTS and answer.reasons == ("index_lagging",)

    async def test_v14_an_embedder_that_fails_is_dense_unavailable_never_none(self, world: World, caplog: pytest.LogCaptureFixture) -> None:
        echo = "-".join(("SECRET", "query", "echo"))  # never a literal: the traceback shows this source line

        async def down() -> None:
            raise _Crash(echo)

        world.embedder.before_embed = down
        with caplog.at_level(logging.DEBUG):
            answer = await self._search(world, "anything", seq=0)
        assert (answer.outcome, answer.reasons, answer.items) == (SearchOutcome.INCOMPLETE, ("dense_unavailable",), ())
        failure_line(caplog.records, "memory_search.dense_unavailable", "internal", logging.ERROR, "SECRET-query-echo")

    async def test_v14_another_partition_or_org_is_never_found(self, world: World) -> None:
        await self._days(world, 0, partition=OTHER)
        await self._days(world, 0, partition=TEAM_SAME_ID)
        answer = await self._search(world, "note 1", seq=0)
        assert answer.items == ()
        mine = world.org
        world.org = uuid.uuid4().hex[:24]
        await self._days(world, 0)
        world.org = mine
        assert (await self._search(world, "note 1", seq=0)).items == ()

    async def test_v14_kinds_narrow_the_search(self, world: World) -> None:
        world.authority.put(world.org, world.item(PERSON, 1, kind="part"))
        world.authority.put(world.org, world.item(PERSON, 2, kind="kept"))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
        answer = await self._search(world, "line", kinds=("kept",))
        assert [f.hit.part_id for f in answer.items] == ["item-2"]

    async def test_v14_spans_of_one_part_never_crowd_out_the_parts_asked_for(self, world: World) -> None:
        """A part may have any number of spans: ten of part 1 match the query exactly, part 2 ranks eleventh, and a search for
        two parts still finds both (the request widens past the first read of four spans a part)."""
        line = " ".join(["topic"] * 10)
        world.authority.put(world.org, world.item(PERSON, 1, canonical_line=line, spans=tuple((6 * i, 6 * i + 5) for i in range(10))))
        world.authority.put(world.org, world.item(PERSON, 2, canonical_line="topic!", spans=((0, 6),)))
        await world.run(world.projector().catch_up(world.org, PERSON))
        with for_org(world.org, job="test"):
            await world.service.make_searchable(world.index.collection)
        answer = await self._search(world, "topic", limit=2)
        assert answer.outcome is SearchOutcome.RESULTS
        assert [f.hit.part_id for f in answer.items] == ["item-1", "item-2"]

    async def test_v14_a_reset_while_the_query_embeds_is_never_none(self, world: World) -> None:
        """Coverage read before the search vouched for the partition; an org reset that empties it meanwhile leaves no hits, and
        the answer says the index is behind instead of ``none``."""
        from app.modules.memory_index.model_change import reset_for_model_change

        await self._days(world, 0)

        async def reset_meanwhile() -> None:
            with for_org(world.org, job="test"):
                await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)

        world.embedder.before_embed = reset_meanwhile
        answer = await self._search(world, "note 1")
        assert (answer.outcome, answer.reasons, answer.items) == (SearchOutcome.INCOMPLETE, ("index_lagging",), ())
