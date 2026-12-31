"""What a record's write costs the store and the graph with the point writer, and what the completion check does.

A counting fake store sits behind the real ``VectorStore`` write path (``_write_and_verify`` -> ``_process_document_chunks`` -> the
writer), so the numbers are the ones a record produces.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from langchain_core.documents import Document

from app.exceptions.indexing_exceptions import (
    EmbeddingError,
    IndexingError,
    VectorStoreError,
)
from app.modules.transformers import vectorstore as vsmod
from app.modules.transformers.point_writer import PointWriter
from app.modules.transformers.vector_budget import vector_budget, wire_slots
from app.services.vector_db.models import WireCosts
from app.utils import indexing_timing as timing
from tests.support.eventually import until
from tests.support.settle import settle
from tests.unit.modules.transformers.test_vectorstore_deep import _make_vectorstore_p1

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.modules.transformers.vectorstore import VectorStore

pytestmark = pytest.mark.usefixtures("bound_org")

DIM = 8
BASE_UPSERTS_PER_2500 = 50  # today's path: one waited upsert per 50-document batch


@pytest.fixture(autouse=True)
def _nothing_held_at_the_end() -> Iterator[None]:
    yield
    assert vector_budget().held == 0, "a byte reservation outlived the test"
    assert wire_slots().in_use == 0, "wire bytes outlived the test"


def fence_stub() -> SimpleNamespace:
    """A fence whose ids are the plain ones (a MagicMock's ``point_id`` would give every point one id)."""
    return SimpleNamespace(token="e1", collection="c", point_id=lambda base: base)


def docs(n: int, start: int = 0) -> list[Document]:
    return [
        Document(page_content=f"block number {start + i}", metadata={"blockId": f"b{start + i}", "virtualRecordId": "vr-1", "orgId": "org-1"})
        for i in range(n)
    ]


class World:
    """A store that keeps what is written, counts calls, and can lose, delay or fail writes."""

    def __init__(self) -> None:
        self.stored: dict[str, Any] = {}
        self.upserts: list[int] = []
        self.id_reads: list[int] = []
        self.order: list[str] = []
        self.lose: set[str] = set()
        self.appear_after_reads = 0
        self.hidden: dict[str, int] = {}
        self.store_gate: asyncio.Event | None = None  # when set, every write stays in flight until the test opens it
        self.fail_on: set[int] = set()
        self.strong_error: BaseException | None = None
        self.dtypes: set[str] = set()


def make_store(world: World, *, local: bool = False) -> VectorStore:
    vs = _make_vectorstore_p1()
    vdb = vs.vector_db_service
    vdb.wire_costs = MagicMock(return_value=WireCosts(
        per_point=320, dense_per_dim=25, sparse_per_nnz=36, payload_factor=1.25, per_key=24, text_escaped=True, per_flush=16_384,
    ))
    vdb.prepare_points = AsyncMock(side_effect=lambda pts: pts)

    def strong() -> nullcontext[None]:
        if world.strong_error is not None:
            raise world.strong_error
        return nullcontext()

    vdb.strong_reads = MagicMock(side_effect=strong)

    async def upsert(collection_name: str, points: list) -> None:
        n = len(world.upserts) + 1
        world.upserts.append(len(points))
        world.order.append(f"upsert{n}")
        for p in points:
            world.dtypes.add(str(getattr(p.dense_vector, "dtype", "list")))
        if world.store_gate is not None:
            await world.store_gate.wait()
        await asyncio.sleep(0)  # a write is in flight for at least one turn of the loop
        if n in world.fail_on:
            raise ConnectionError("store down")
        for p in points:
            if p.id not in world.lose:
                world.stored[p.id] = p
        world.order.append(f"ack{n}")

    async def existing(collection_name: str, ids: list[str]) -> set[str]:
        world.id_reads.append(len(ids))
        world.order.append("read")
        out = set()
        for i in ids:
            if i not in world.stored:
                continue
            left = world.hidden.get(i, 0)
            if left > 0:
                world.hidden[i] = left - 1
                continue
            out.add(i)
        return out

    vdb.upsert_points = AsyncMock(side_effect=upsert)
    vdb.existing_point_ids = AsyncMock(side_effect=existing)
    vs.embedding_provider = "openai"
    vs.embedding_size = DIM
    vs._is_local_cpu_embedding = MagicMock(return_value=local)
    vs._batches_by_tokens = MagicMock(return_value=False)
    vs._compute_sparse_embeddings = AsyncMock(side_effect=lambda texts: [None] * len(texts))

    async def embed(texts: list[str], record_id: str, witnessed: list | None = None, **_kw: object) -> list[list[float]]:
        world.order.append("embed")
        return [[0.5] * DIM for _ in texts]

    vs._embed_documents_with_retry = AsyncMock(side_effect=embed)
    guard = MagicMock()
    guard.capture = AsyncMock(return_value=fence_stub())
    guard.verify_batch = AsyncMock()
    vs._guard = guard
    vs._confirm_batch = AsyncMock()
    return vs


# -- the numbers a record costs ---------------------------------------------------------------------------------------


async def test_calls_and_flushes_per_record() -> None:
    world = World()
    vs = make_store(world)
    await vs._write_and_verify(docs(2500), "rec-1", "c")
    assert world.upserts == [500] * 5, "2,500 points leave in five flushes (today's path: 50 upserts)"
    assert len(world.upserts) * 10 <= BASE_UPSERTS_PER_2500
    assert sum(world.id_reads) == 2500 and len(world.id_reads) <= 5
    assert len(world.upserts) + len(world.id_reads) <= 12 - 2, "5 upserts and 5 id reads leave room for the resolve and the refresh"
    assert len(world.stored) == 2500


async def test_the_dense_vectors_are_float32_rows() -> None:
    world = World()
    vs = make_store(world)
    await vs._write_and_verify(docs(120), "rec-1", "c")
    assert world.dtypes == {"float32"}


async def test_no_id_is_read_before_every_flush_is_acknowledged() -> None:
    world = World()
    vs = make_store(world)
    await vs._write_and_verify(docs(1200), "rec-1", "c")
    first_read = world.order.index("read")
    acks = [f"ack{i}" for i in range(1, len(world.upserts) + 1)]
    assert len(acks) == 3 and [o for o in world.order[:first_read] if o.startswith("ack")] == acks, world.order


async def test_precision_is_verified_and_confirmed_once_per_flush() -> None:
    world = World()
    vs = make_store(world)

    async def embed(texts: list[str], record_id: str, witnessed: list | None = None, **_kw: object) -> list[list[float]]:
        witnessed.append(("fp32", False))
        return [[0.5] * DIM for _ in texts]

    vs._embed_documents_with_retry = AsyncMock(side_effect=embed)
    await vs._write_and_verify(docs(2500), "rec-1", "c")
    assert vs._guard.verify_batch.await_count == 5, "today: one per 50-document batch (50)"
    assert vs._confirm_batch.await_count == 5


async def test_the_embedding_does_not_wait_for_the_store() -> None:
    world = World()
    world.store_gate = asyncio.Event()
    vs = make_store(world)
    async with PointWriter(vs.vector_db_service, "c", dims=DIM) as writer:
        # hangs (and the backstop fails it) if the batch waits for its write, which only completes once the gate opens below
        await settle(vs._embed_and_upsert_documents(docs(50), "rec-1", "c", fence=fence_stub(), writer=writer))
        assert world.stored == {}, "a batch hands its points over and goes on to the next embed"
        world.store_gate.set()
        await writer.drain()
    assert world.upserts == [50]


async def test_a_local_embedder_alternates_embed_and_write() -> None:
    world = World()
    vs = make_store(world, local=True)
    with patch.object(vsmod, "_LOCAL_CPU_DOCUMENT_BATCH_SIZE", 10), patch.object(vsmod, "_LOCAL_CPU_DOCUMENT_BATCH_CHARS", 10_000):
        await vs._write_and_verify(docs(30), "rec-1", "c")
    writes = [o for o in world.order if o != "read" and not o.startswith("ack")]
    assert writes == ["embed", "upsert1", "embed", "upsert2", "embed", "upsert3"]


async def test_a_batch_that_fails_after_three_were_pushed_writes_their_points_first() -> None:
    world = World()
    vs = make_store(world)
    calls = 0

    async def embed(texts: list[str], record_id: str, witnessed: list | None = None, **_kw: object) -> list[list[float]]:
        nonlocal calls
        calls += 1
        if calls == 4:
            raise RuntimeError("provider error")
        return [[0.5] * DIM for _ in texts]

    vs._embed_documents_with_retry = AsyncMock(side_effect=embed)
    with pytest.raises(VectorStoreError) as err:
        await vs._write_and_verify(docs(200), "rec-1", "c")
    assert err.value.details["batch_index"] == 3
    assert len(world.stored) == 150, "the points already embedded and paid for are written before the error is raised"


async def test_a_flush_that_fails_fails_the_record_without_further_embedding() -> None:
    world = World()
    world.fail_on = {1}
    vs = make_store(world)
    with pytest.raises(VectorStoreError):
        await vs._write_and_verify(docs(3000), "rec-1", "c")
    assert vs._embed_documents_with_retry.await_count < 60


# -- the time of the write on the record's timeline -------------------------------------------------------------------


@pytest.fixture
def timeline() -> Iterator[timing.RecordTimeline]:
    opened, token = timing.begin_record("rec-1")
    yield opened
    timing.end_record(opened, token, outcome="ok")


def _store_stage_ok(timeline: timing.RecordTimeline) -> bool:
    """Whether the ``store`` stage succeeded: what its ``indexing.stage.completed`` event says."""
    return next(ok for name, _s, _n, ok in timeline.stage_facts() if name == "store")


@pytest.mark.parametrize("local", [False, True], ids=["concurrent", "sequential"])
async def test_the_wait_for_the_last_flushes_and_the_check_are_timed(timeline: timing.RecordTimeline, local: bool) -> None:
    vs = make_store(World(), local=local)
    await vs._write_and_verify(docs(3), "rec-1", "c")
    totals = timeline.stage_totals()
    assert totals["vector.drain"][0] == 1 and totals["vector.exists"][0] == 1
    assert _store_stage_ok(timeline) is True


async def test_a_flush_that_fails_in_the_drain_fails_the_store_stage(timeline: timing.RecordTimeline) -> None:
    world = World()
    world.fail_on = {1}
    vs = make_store(world)
    with pytest.raises(VectorStoreError):
        await vs._write_and_verify(docs(3), "rec-1", "c")
    assert timeline.stage_totals()["vector.drain"][0] == 1
    assert _store_stage_ok(timeline) is False


async def test_a_record_cancelled_while_the_store_holds_its_write_fails_the_store_stage(timeline: timing.RecordTimeline) -> None:
    # A record's time limit cancels it where it waits: here, on a store that does not answer.
    world = World()
    world.store_gate = asyncio.Event()
    vs = make_store(world)
    run = asyncio.create_task(vs._write_and_verify(docs(3), "rec-1", "c"))
    assert await until(lambda: bool(world.upserts))
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert timeline.stage_totals()["vector.drain"][0] == 1
    assert _store_stage_ok(timeline) is False


# -- the completion check ---------------------------------------------------------------------------------------------


class Apply:
    """The apply path: a lease is held and the record is passed."""

    def __init__(self) -> None:
        self.handle = MagicMock(confirm=AsyncMock(return_value=True))

    def __enter__(self) -> Apply:
        self.token = vsmod._HELD_LEASE.set(self.handle)
        return self

    def __exit__(self, *a: object) -> None:
        vsmod._HELD_LEASE.reset(self.token)


@pytest.fixture
def fast_deadline(monkeypatch) -> None:
    monkeypatch.setattr(vsmod, "_WRITE_VERIFY_DEADLINE_S", 0.4)


async def test_ids_that_appear_during_the_poll_are_not_written_again() -> None:
    # The default deadline (seconds) is far above the three reads' 0.3 s of backoff, so a slow scheduler cannot expire it here;
    # what ends the poll is the ids appearing, not the clock.
    world = World()
    vs = make_store(world)
    d = docs(300)
    # every id is invisible to its first two reads: replica lag
    ids = [vsmod.deterministic_point_id(x.metadata, x.page_content, fence_stub()) for x in d]
    world.hidden = dict.fromkeys(ids, 2)
    vs._run_superseded = AsyncMock(return_value=False)
    with Apply():
        await vs._write_and_verify(d, "rec-1", "c", fence=fence_stub(), record=MagicMock())
    assert sum(world.upserts) == 300, "no re-send"
    assert len(world.id_reads) >= 3


async def test_a_document_with_only_invisible_text_is_neither_written_nor_expected(fast_deadline) -> None:
    # A batch drops it (a provider would skip it); a completion check that still expected its point would re-send it under the
    # lease, drop it again, and fail the record.
    world = World()
    vs = make_store(world)
    blank = Document(page_content="\u200b", metadata={"blockId": "summary", "virtualRecordId": "vr-1", "orgId": "org-1"})
    vs._run_superseded = AsyncMock(return_value=False)
    with Apply(), patch.object(vsmod, "_require_lease", AsyncMock()) as require:
        await vs._write_and_verify([*docs(3), blank], "rec-1", "c", fence=fence_stub(), record=MagicMock())
    assert world.upserts == [3]
    assert require.await_count == 0, "nothing is missing, so nothing is sent again"


async def test_a_point_deleted_after_an_earlier_read_saw_it_is_not_counted_as_stored(fast_deadline) -> None:
    # The first read sees every point but one still hidden by replica lag; right after it, another path deletes a point that read
    # saw. Success needs one read of the whole set, so the deleted point is found missing and sent again.
    world = World()
    vs = make_store(world)
    fence = fence_stub()
    d = docs(20)
    ids = [vsmod.deterministic_point_id(x.metadata, x.page_content, fence) for x in d]
    world.hidden = {ids[1]: 1}
    real_existing = vs.vector_db_service.existing_point_ids.side_effect

    async def existing(collection_name: str, asked: list[str]) -> set[str]:
        found = await real_existing(collection_name, asked)
        if len(world.id_reads) == 1:
            world.stored.pop(ids[0])  # deleted after the first read saw it
        return found

    vs.vector_db_service.existing_point_ids.side_effect = existing
    vs._run_superseded = AsyncMock(return_value=False)
    with Apply(), patch.object(vsmod, "_require_lease", AsyncMock()):
        await vs._write_and_verify(d, "rec-1", "c", fence=fence, record=MagicMock())
    assert world.upserts == [20, 1], "the deleted point is sent again"
    assert set(world.stored) == set(ids)


async def test_a_failed_revision_read_is_not_taken_for_a_deletion(fast_deadline) -> None:
    # The presence read answers, the revision read right after it fails: like the real provider, the fake answers None on a
    # failure unless asked to raise. Read as "deleted", the missing point would be left unwritten and the record completed.
    world = World()
    vs = make_store(world)
    fence = fence_stub()
    d = docs(10)
    world.lose = {vsmod.deterministic_point_id(d[0].metadata, d[0].page_content, fence)}
    after_write: list[bool] = []

    async def get_document(key: str, collection: str, *a: object, raise_on_error: bool = False) -> dict | None:
        if not world.upserts:
            return {"_key": key}
        after_write.append(raise_on_error)
        if len(after_write) == 1:
            return {"_key": key}  # the presence check
        if raise_on_error:
            raise ConnectionError("graph unreachable")
        return None

    vs.graph_provider.get_document = AsyncMock(side_effect=get_document)
    with Apply(), patch.object(vsmod, "_require_lease", AsyncMock()) as require:
        with pytest.raises(ConnectionError):
            await vs._write_and_verify(d, "rec-1", "c", fence=fence, record=MagicMock())
    assert world.upserts == [10] and require.await_count == 0


async def test_exactly_the_missing_documents_are_sent_again_under_the_lease(fast_deadline) -> None:
    world = World()
    vs = make_store(world)
    fence = fence_stub()
    d = docs(100)
    lost = {vsmod.deterministic_point_id(x.metadata, x.page_content, fence) for x in d[10:14]}
    world.lose = set(lost)
    vs._run_superseded = AsyncMock(return_value=False)
    real_upsert = vs.vector_db_service.upsert_points.side_effect

    async def heal(collection_name, points) -> None:
        if world.upserts:
            world.lose = set()  # the second write lands
        await real_upsert(collection_name, points)

    vs.vector_db_service.upsert_points.side_effect = heal
    with Apply() as lease, patch.object(vsmod, "_require_lease", AsyncMock()) as require:
        await vs._write_and_verify(d, "rec-1", "c", fence=fence, record=MagicMock())
    assert world.upserts == [100, 4]
    assert require.await_count == 1
    assert len(world.stored) == 100
    del lease


async def test_still_missing_after_the_resend_fails_naming_the_count(fast_deadline) -> None:
    world = World()
    vs = make_store(world)
    fence = fence_stub()
    d = docs(20)
    world.lose = {vsmod.deterministic_point_id(x.metadata, x.page_content, fence) for x in d[:3]}
    vs._run_superseded = AsyncMock(return_value=False)
    with Apply(), patch.object(vsmod, "_require_lease", AsyncMock()):
        with pytest.raises(IndexingError, match=r"3 of 20 points are missing after a re-send"):
            await vs._write_and_verify(d, "rec-1", "c", fence=fence, record=MagicMock())


async def test_a_strong_read_that_raises_falls_back_to_one_default_read(fast_deadline) -> None:
    world = World()
    world.strong_error = RuntimeError("not enough active replicas")
    vs = make_store(world)
    await vs._write_and_verify(docs(40), "rec-1", "c")
    assert world.upserts == [40] and len(world.id_reads) == 1


async def test_a_default_read_that_raises_too_propagates(fast_deadline) -> None:
    world = World()
    world.strong_error = RuntimeError("replicas")
    vs = make_store(world)
    vs.vector_db_service.existing_point_ids.side_effect = ConnectionError("store down")
    with pytest.raises(ConnectionError):
        await vs._write_and_verify(docs(10), "rec-1", "c")


async def test_a_record_deleted_meanwhile_is_not_written_again_and_does_not_fail(fast_deadline) -> None:
    world = World()
    vs = make_store(world)
    fence = fence_stub()
    d = docs(10)
    world.lose = {vsmod.deterministic_point_id(x.metadata, x.page_content, fence) for x in d}
    async def get_document(*a: object, **k: object) -> dict | None:
        return {"_key": "rec-1"} if not world.upserts else None  # present for the batches, gone once they were written

    vs.graph_provider.get_document = AsyncMock(side_effect=get_document)
    vs._run_superseded = AsyncMock(return_value=False)  # so only the record's absence can end the check without a re-send
    with Apply(), patch.object(vsmod, "_require_lease", AsyncMock()) as require:
        await vs._write_and_verify(d, "rec-1", "c", fence=fence, record=MagicMock())
    assert world.upserts == [10]
    assert require.await_count == 0, "the record is gone: no re-send, so no lease is asked for"


async def test_an_unowned_writer_reports_what_is_missing_and_never_writes_again(fast_deadline) -> None:
    world = World()
    vs = make_store(world)
    fence = fence_stub()
    d = docs(10)
    world.lose = {vsmod.deterministic_point_id(x.metadata, x.page_content, fence) for x in d[:2]}
    missing = await vs._write_and_verify(d, "rec-1", "c", fence=fence)  # no lease, no record: the summary and class-unit writers
    assert world.upserts == [10]
    assert missing == world.lose, "the caller is told which points are missing"


async def test_a_degraded_read_is_logged_as_a_text_free_classified_failure(fast_deadline, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from tests.support.log_capture import failure_line

    world = World()
    world.strong_error = RuntimeError("not enough active replicas: the-replica-text")
    vs = make_store(world)
    vs.logger = logging.getLogger("test.vector_write.degraded")
    with caplog.at_level(logging.WARNING, logger=vs.logger.name):
        await vs._write_and_verify(docs(4), "rec-1", "c")
    fields = failure_line(caplog.records, "vector_write.verify_degraded", "internal", logging.WARNING, "the-replica-text")
    assert fields["error_type"] == "RuntimeError"


async def test_a_write_that_does_not_verify_derives_no_point_ids_for_a_check() -> None:
    derived = {}
    for verify in (True, False):
        world = World()
        vs = make_store(world)
        with patch.object(vsmod, "deterministic_point_id", wraps=vsmod.deterministic_point_id) as ids:
            assert await vs._write_and_verify(docs(5), "rec-1", "c", fence=fence_stub(), verify=verify) == set()
        derived[verify] = ids.call_count
        assert world.upserts == [5] and (world.id_reads == []) is not verify
    assert derived[False] == derived[True] - 5, f"the ids of the check are derived without a check: {derived}"


async def test_a_newer_revision_is_not_overwritten_by_a_resend(fast_deadline) -> None:
    world = World()
    vs = make_store(world)
    fence = fence_stub()
    d = docs(10)
    world.lose = {vsmod.deterministic_point_id(x.metadata, x.page_content, fence) for x in d[:2]}
    vs._run_superseded = AsyncMock(return_value=True)
    with Apply():
        await vs._write_and_verify(d, "rec-1", "c", fence=fence, record=MagicMock())
    assert world.upserts == [10]


async def test_a_resumed_run_that_misses_a_point_fails_even_without_a_lease(fast_deadline) -> None:
    world = World()
    vs = make_store(world)
    fence = fence_stub()
    d = docs(10)
    ids = [vsmod.deterministic_point_id(x.metadata, x.page_content, fence) for x in d]
    attempt = MagicMock()
    vs._drop_points_of_other_runs = AsyncMock()
    with pytest.raises(IndexingError, match="incomplete"):
        await vs._fence_and_verify(attempt, "key", ids, "rec-1", "vr-1", "c", "org-1", documents=d, fence=fence)


def test_rows_are_a_matrix_view_and_a_ragged_batch_still_converts() -> None:
    rows = vsmod._float32_rows([[0.1] * 4, [0.2] * 4])
    assert all(r.dtype == np.float32 and r.shape == (4,) for r in rows)
    assert rows[0].base is rows[1].base
    ragged = vsmod._float32_rows([[0.1] * 4, [0.2] * 3])
    assert [r.shape for r in ragged] == [(4,), (3,)]


async def test_a_batch_whose_vectors_do_not_match_its_documents_writes_nothing_instead_of_shifting_them() -> None:
    # The recovery of a short answer is the embedding step's; this is the last check before points are built: a count that still
    # differs must never pair vectors with the wrong documents.
    world = World()
    vs = make_store(world)
    batch = docs(5)
    fence = fence_stub()
    with pytest.raises(EmbeddingError, match="4 dense and 5 sparse vectors for 5 texts"):
        async with vs._point_writer("c", fence) as writer:
            await vs._write_embedded_batch(batch, [None] * 5, [[0.5] * DIM for _ in range(4)], [], None, "rec-1", fence, writer)
    assert world.upserts == [] and world.stored == {}


async def test_a_document_with_no_text_is_skipped_and_the_others_keep_their_own_vector_and_position() -> None:
    world = World()
    vs = make_store(world)
    batch = docs(5)
    batch[2] = Document(page_content="", metadata=batch[2].metadata)
    sent: list[list[str]] = []

    async def embed(texts: list[str], record_id: str, witnessed: list | None = None, **_kw: object) -> list[list[float]]:
        sent.append(list(texts))
        return [[float(i)] * DIM for i, _ in enumerate(texts)]

    vs._embed_documents_with_retry = AsyncMock(side_effect=embed)
    await vs._write_and_verify(batch, "rec-1", "c")
    assert sent == [["block number 0", "block number 1", "block number 3", "block number 4"]]
    by_block = {p.payload["metadata"]["blockId"]: float(p.dense_vector[0]) for p in world.stored.values()}
    assert by_block == {"b0": 0.0, "b1": 1.0, "b3": 2.0, "b4": 3.0}


async def test_a_lost_lease_during_the_completion_check_is_a_handback_not_a_failed_record() -> None:
    from app.modules.pipeline.leases import LeaseLost, RecordBusy

    world = World()
    vs = make_store(world)
    vs.require_matching_precision_before_delete = AsyncMock()
    vs.delete_embeddings = AsyncMock()
    vs._write_and_verify = AsyncMock(side_effect=LeaseLost("the lease lapsed during the re-send"))
    with pytest.raises(RecordBusy):
        await vs._create_embeddings(docs(3), "rec-1", "vr-1", "c")


async def test_the_providers_lists_are_dropped_before_the_handoff_waits_for_room() -> None:
    import gc
    import weakref

    class Lists(list):
        pass

    world = World()
    vs = make_store(world)
    seen: list[bool] = []
    holder: list[weakref.ref] = []

    async def embed(texts: list[str], record_id: str, witnessed: list | None = None, **_k: object) -> list[list[float]]:
        lists = Lists([[0.5] * DIM for _ in texts])
        holder.append(weakref.ref(lists))
        return lists

    vs._embed_documents_with_retry = AsyncMock(side_effect=embed)
    async with PointWriter(vs.vector_db_service, "c", dims=DIM) as writer:
        real_push = writer.push

        async def push(points, documents, reservation, key) -> None:
            gc.collect()
            seen.append(holder[0]() is None)
            await real_push(points, documents, reservation, key)

        writer.push = push  # type: ignore[method-assign]
        await vs._embed_and_upsert_documents(docs(5), "rec-1", "c", fence=fence_stub(), writer=writer)
        await writer.drain()
    assert seen == [True], "the provider's lists were still referenced when the handoff began"


# -- a run that writes a replacement copy ------------------------------------------------------------------------------------------

OLD, OWN, OTHER = "vr-old", "vr-own", "vr-other"


def _replacing_run(world: World, pending: str) -> tuple[VectorStore, SimpleNamespace, list[Document], set[str]]:
    """The record still serves OLD and names ``pending`` as its pending copy; the run writes OWN and one of its points is lost."""
    vs = make_store(world)
    fence = fence_stub()
    d = docs(10)
    lost = {vsmod.deterministic_point_id(d[3].metadata, d[3].page_content, fence)}
    world.lose = set(lost)
    real_upsert = vs.vector_db_service.upsert_points.side_effect

    async def heal(collection_name: str, points: list) -> None:
        if world.upserts:
            world.lose = set()  # the second write lands
        await real_upsert(collection_name, points)

    vs.vector_db_service.upsert_points.side_effect = heal
    vs.graph_provider.get_document = AsyncMock(
        return_value={"_key": "rec-1", "virtualRecordId": OLD, "pendingVirtualRecordId": pending},
    )
    return vs, SimpleNamespace(id="rec-1", virtual_record_id=OWN, md5_hash=None), d, lost


async def test_a_run_writing_its_own_pending_copy_sends_a_missing_point_again(fast_deadline) -> None:
    # The record serves the old copy until the commit; one missing point of the new copy would otherwise go unnoticed whenever
    # another point of its block remains (the commit's check is per block).
    world = World()
    vs, record, d, lost = _replacing_run(world, pending=OWN)
    with Apply(), patch.object(vsmod, "_require_lease", AsyncMock()) as require:
        await vs._write_and_verify(d, "rec-1", "c", fence=fence_stub(), record=record)
    assert world.upserts == [10, 1] and require.await_count == 1
    assert lost <= set(world.stored)


async def test_a_run_whose_pending_copy_another_run_replaced_sends_nothing_again(fast_deadline) -> None:
    # Named mutation: treating any pending copy as the run's own sends the point of a copy another run now owns.
    world = World()
    vs, record, d, _ = _replacing_run(world, pending=OTHER)
    with Apply(), patch.object(vsmod, "_require_lease", AsyncMock()) as require:
        await vs._write_and_verify(d, "rec-1", "c", fence=fence_stub(), record=record)
    assert world.upserts == [10] and require.await_count == 0


async def test_the_stray_sweep_still_treats_a_copy_not_yet_served_as_another_revision() -> None:
    # Named mutation: the sweep asking with ``own_pending`` would delete from a copy the record does not serve yet.
    world = World()
    vs, record, _, _ = _replacing_run(world, pending=OWN)
    with patch.object(vsmod, "_require_lease", AsyncMock()):
        assert await vs._still_current(record) is False
    assert await vs._run_superseded(record) is True
    assert await vs._run_superseded(record, own_pending=True) is False


async def test_each_batch_is_checked_against_the_collection_s_model_before_it_is_written() -> None:
    world = World()
    vs = make_store(world)
    vs.model_name = "bge-m3"
    vs.collection_registry.check_writer_model = AsyncMock()
    fence = fence_stub()
    await vs._write_and_verify(docs(3), "rec-1", "c", fence=fence)
    # With the batch's epoch: one bound to another model by a relabel refuses it too.
    vs.collection_registry.check_writer_model.assert_awaited_with("c", "bge-m3", fence)
    assert world.upserts == [3]


async def test_a_batch_of_another_model_writes_nothing_and_holds_no_bytes() -> None:
    world = World()
    vs = make_store(world)
    vs.collection_registry.check_writer_model = AsyncMock(side_effect=IndexingError("the collection holds vectors of another model"))
    with pytest.raises(Exception) as caught:  # the batch's failure is wrapped; its cause is the refusal
        await vs._write_and_verify(docs(3), "rec-1", "c", fence=fence_stub())
    chain, e = [], caught.value
    while e is not None:
        chain.append(str(e))
        e = e.__cause__
    assert any("another model" in m for m in chain), chain
    assert world.upserts == []
