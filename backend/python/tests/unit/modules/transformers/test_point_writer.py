"""The record's point writer: flush sizes, bounds, context copies, failures, cancellation and the bytes it holds."""

from __future__ import annotations

import asyncio
import contextvars
import random
from typing import TYPE_CHECKING, Never

import numpy as np
import pytest

from app.exceptions.indexing_exceptions import VectorStoreError
from app.exceptions.non_retryable import NonRetryableError
from app.modules.transformers import point_writer as pw
from app.modules.transformers import vector_budget as vb
from app.modules.transformers.point_writer import PointWriter, PrecisionKey
from app.services.llm_gateway.limiter import ByteBudget, WireSlots
from app.services.messaging.precision_flip import PrecisionFlip
from app.services.vector_db import traffic
from app.services.vector_db.models import VectorPoint, WireCosts
from tests.support.eventually import until
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Iterator

DIMS = 8
KEY = PrecisionKey(None, None, False)


class FakeStore:
    """A store that records every upsert and can be slowed, failed, or inspected at call time."""

    def __init__(self, delay: float = 0.0, fail_on: set[int] | None = None, costs: WireCosts | None = None) -> None:
        self.delay = delay
        self.fail_on = fail_on or set()
        self.calls: list[dict] = []
        self.sizes: list[int] = []
        self.prepared: list[int] = []
        self.in_store = 0
        self.max_in_store = 0
        self.seen: list = []
        self.costs = costs or WireCosts(per_point=100, dense_per_dim=4, sparse_per_nnz=9, payload_factor=1.0, per_key=0, text_escaped=False, per_flush=0)
        self.spy = None

    def wire_costs(self) -> WireCosts:
        return self.costs

    async def prepare_points(self, points: list[VectorPoint]) -> list[VectorPoint]:
        self.prepared.append(len(points))
        return points

    async def upsert_points(self, **kwargs) -> None:
        self.calls.append(kwargs)
        n = len(self.calls)
        self.sizes.append(len(kwargs["points"]))
        self.in_store += 1
        self.max_in_store = max(self.max_in_store, self.in_store)
        try:
            if self.spy is not None:
                self.seen.append(self.spy())
            await asyncio.sleep(self.delay)
            if n in self.fail_on:
                raise ConnectionError("store down")
        finally:
            self.in_store -= 1


def points(n: int, start: int = 0, text: str = "text") -> list[VectorPoint]:
    return [
        VectorPoint(id=f"p{start + i}", dense_vector=np.zeros(DIMS, dtype=np.float32), payload={"page_content": text, "metadata": {"a": 1}})
        for i in range(n)
    ]


def charge(pts) -> int:
    return sum(vb.point_charge(p) for p in pts)


@pytest.fixture
def gates() -> Iterator[tuple[ByteBudget, WireSlots]]:
    budget = ByteBudget(64 * 1024 * 1024, buffer_share=48 * 1024 * 1024)
    wire = WireSlots(16 * 1024 * 1024)
    yield budget, wire
    assert budget.held == 0, "a byte reservation outlived the test"
    assert wire.in_use == 0, "wire bytes outlived the test"


def writer(store, gates, **kw) -> PointWriter:
    budget, wire = gates
    kw.setdefault("linger_s", 30.0)
    return PointWriter(store, "col", dims=DIMS, budget=budget, wire=wire, **kw)


async def push(w, budget, pts, key=KEY, reserve=True) -> None:
    r = await budget.reserve(charge(pts)) if reserve else None
    await w.push(pts, [None] * len(pts), r, key)


async def test_flushes_are_500_and_waited_with_keyword_arguments(gates) -> None:
    store = FakeStore()
    async with writer(store, gates) as w:
        for i in range(50):
            await push(w, gates[0], points(50, i * 50))
        await w.drain()
    assert store.sizes == [500] * 5
    assert all(set(c) == {"collection_name", "points"} for c in store.calls)
    assert sum(store.sizes) == 2500 and len({p.id for c in store.calls for p in c['points']}) == 2500


async def test_the_remainder_flushes_at_drain(gates) -> None:
    store = FakeStore()
    async with writer(store, gates) as w:
        for i in range(55):
            await push(w, gates[0], points(50, i * 50)[: 50 if i < 54 else 30])
        await w.drain()
    assert store.sizes.count(500) == 5 and sum(store.sizes) == 2730


async def test_a_small_record_does_not_wait_for_the_linger(gates) -> None:
    store = FakeStore()
    # The linger is far longer than the hang backstop, so a drain that waited for it fails instead of passing late.
    async with writer(store, gates, linger_s=3600.0) as w:
        await push(w, gates[0], points(30))
        await settle(w.drain())
    assert store.sizes == [30]


async def test_a_partial_buffer_goes_when_a_reservation_already_waits_and_there_is_no_linger(gates) -> None:
    # The waiter's pressure call came while the writer held nothing. The batch then shrinks its reservation to what its points
    # hold, which is still too little for the waiter (no grant, so no second call): the buffered points must go anyway.
    _, wire = gates
    store = FakeStore()
    pts = points(40)
    budget = ByteBudget(2 * charge(pts))
    batch = await budget.reserve(2 * charge(pts))
    async with PointWriter(store, "col", dims=DIMS, budget=budget, wire=wire, linger_s=0.0) as w:
        waiter = asyncio.create_task(budget.reserve(charge(pts) + 1))
        assert await until(lambda: budget.waiting == 1)
        await w.push(pts, [None] * len(pts), batch, KEY)
        flushed = await until(lambda: store.sizes == [40], timeout=2.0)
        await w.drain()
        (await settle(waiter)).release()
    assert flushed, "the partial buffer stayed while a reservation waited for its bytes"
    assert budget.held == 0


async def test_a_failed_record_gives_back_the_bytes_of_its_buffered_tail(gates) -> None:
    # A full batch is in flight and fails while a partial tail waits in the buffer. The tail is never written now, and a batch of the
    # same record that waits for bytes may be waiting for exactly the tail's: they go back when the failure is recorded, not when
    # the writer closes.
    budget, _ = gates
    store = FakeStore(delay=0.05, fail_on={1})
    async with writer(store, gates, batch_points=50) as w:
        await push(w, budget, points(50))
        await push(w, budget, points(20, 50))  # the tail: buffered until the linger
        assert await until(lambda: w.failed)
        assert await until(lambda: budget.held == 0, timeout=2.0), f"{budget.held} bytes still held by a failed record's tail"
        with pytest.raises(VectorStoreError):
            await w.drain()


async def test_the_linger_flushes_a_partial_buffer(gates) -> None:
    store = FakeStore()
    async with writer(store, gates, linger_s=0.05) as w:
        await push(w, gates[0], points(30))
        await asyncio.sleep(0.3)
        assert store.sizes == [30]
        await w.drain()


async def test_push_blocks_at_the_per_record_bound_and_resumes(gates) -> None:
    store = FakeStore(delay=0.3)
    async with writer(store, gates, batch_points=10, inflight=2, linger_s=30.0) as w:
        bound = 3 * 10
        for i in range(3):
            await push(w, gates[0], points(10, i * 10))
        extra = asyncio.ensure_future(push(w, gates[0], points(10, 100)))
        await asyncio.sleep(0.05)
        assert w._buffered + w._in_flight == bound
        assert not extra.done(), "the push waits at the bound until a flush ends"
        await extra
        await w.drain()
    assert sum(store.sizes) == 40


async def test_each_flush_sees_the_records_context_and_sets_are_not_shared(gates) -> None:
    var: contextvars.ContextVar[str] = contextvars.ContextVar("rec", default="none")
    other: contextvars.ContextVar[int] = contextvars.ContextVar("other", default=0)
    store = FakeStore(delay=0.02)
    seen: list[tuple[str, int]] = []

    def spy() -> int:
        seen.append((var.get(), other.get()))
        other.set(other.get() + 1)  # invisible to the next flush and to the record
        return var.get()

    store.spy = spy
    var.set("record-a")
    async with writer(store, gates, batch_points=10) as w:
        var.set("record-b")  # after the writer opened: flushes keep the snapshot
        for i in range(4):
            await push(w, gates[0], points(10, i * 10))
        await w.drain()
        assert other.get() == 0
    assert seen == [("record-a", 0)] * 4


async def test_a_key_change_flushes_first(gates) -> None:
    store = FakeStore()
    verified: list[PrecisionKey] = []

    async def verify(key) -> None:
        verified.append(key)

    a, b, c = PrecisionKey("fp32", "e1", False), PrecisionKey("fp32", "e2", False), PrecisionKey("fp32", "e1", True)
    async with writer(store, gates, verify=verify) as w:
        for k in (a, a, b, a, c):
            await push(w, gates[0], points(3), key=k)
        await w.drain()
    assert store.sizes == [6, 3, 3, 3]
    assert verified == [a, b, a, c]


async def test_verify_and_confirm_run_once_per_flush_and_a_failed_verify_writes_nothing(gates) -> None:
    store = FakeStore()
    confirmed = []

    async def verify(key) -> Never:
        raise NonRetryableError("flipped")

    async def confirm(key, docs) -> None:
        confirmed.append(len(docs))

    k = PrecisionKey("fp32", "e", False)
    with pytest.raises(NonRetryableError):
        async with writer(store, gates, verify=verify, confirm=confirm) as w:
            await push(w, gates[0], points(5), key=k)
            await w.drain()
    assert store.calls == [] and confirmed == []


async def test_a_flush_failure_stops_pushes_and_is_classified(gates) -> None:
    store = FakeStore(fail_on={3})
    budget = gates[0]
    async with writer(store, gates, batch_points=5, inflight=1) as w:
        with pytest.raises(VectorStoreError) as err:
            for i in range(30):
                await push(w, budget, points(5, i * 5))
                await asyncio.sleep(0.01)
            await w.drain()
        assert err.value.details["flush_index"] == 3
    assert len(store.calls) == 3, "no flush writes after the failed one"


@pytest.mark.parametrize("exc", [NonRetryableError("no"), PrecisionFlip])
async def test_special_failures_pass_through_unchanged(gates, exc) -> None:
    store = FakeStore()
    err = exc if isinstance(exc, BaseException) else exc.__new__(exc)

    async def boom(**kw) -> Never:
        raise err

    store.upsert_points = boom
    with pytest.raises(type(err)):
        async with writer(store, gates) as w:
            await push(w, gates[0], points(3))
            await w.drain()


async def test_failing_flushes_never_strand_reservations(gates) -> None:
    rnd = random.Random(20261207)
    budget = gates[0]
    small = ByteBudget(8 * 1024 * 1024, buffer_share=6 * 1024 * 1024)
    wire = WireSlots(2 * 1024 * 1024)

    async def one(rec: int) -> None:
        store = FakeStore(delay=0.001, fail_on={i for i in range(1, 40) if rnd.random() < 0.05})
        try:
            async with PointWriter(store, "c", dims=DIMS, budget=small, wire=wire, batch_points=20, linger_s=0.01) as w:
                for i in range(15):
                    pts = points(20, i * 20)
                    await w.push(pts, [None] * 20, await small.reserve(charge(pts)), KEY)
                await w.drain()
        except VectorStoreError:
            pass

    await asyncio.wait_for(asyncio.gather(*[one(r) for r in range(8)]), 10)
    assert small.held == 0 and wire.in_use == 0
    assert budget.held == 0


async def test_cancel_releases_everything(gates) -> None:
    store = FakeStore(delay=5)
    budget, wire = gates

    async def run() -> None:
        async with writer(store, gates, batch_points=10) as w:
            for i in range(5):
                await push(w, budget, points(10, i * 10))
            await asyncio.sleep(10)

    t = asyncio.ensure_future(run())
    await asyncio.sleep(0.1)
    assert budget.held > 0 and wire.in_use > 0
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert budget.held == 0 and wire.in_use == 0


async def test_a_push_cancelled_while_waiting_leaves_the_buffer_alone_and_releases_its_reservation(gates) -> None:
    store = FakeStore(delay=5)
    budget = gates[0]
    async with writer(store, gates, batch_points=5, inflight=1) as w:
        for i in range(2):
            await push(w, budget, points(5, i * 5))
        before = (w._buffered, w._in_flight, budget.held)
        extra = asyncio.ensure_future(push(w, budget, points(5, 99)))
        await asyncio.sleep(0.1)
        assert not extra.done()
        extra.cancel()
        with pytest.raises(asyncio.CancelledError):
            await extra
        assert (w._buffered, w._in_flight) == before[:2]
        assert budget.held == before[2]


async def test_a_push_without_a_reservation_takes_one(gates) -> None:
    store = FakeStore()
    pts = points(10)
    async with writer(store, gates) as w:
        await w.push(pts, [None] * 10, None, KEY)
        assert gates[0].held == charge(pts)
        await w.drain()


async def test_an_undersized_reservation_is_refused_and_released(gates) -> None:
    store = FakeStore()
    pts = points(4)
    r = await gates[0].reserve(charge(pts) - 1)
    async with writer(store, gates) as w:
        with pytest.raises(ValueError):
            await w.push(pts, [None] * 4, r, KEY)
    assert gates[0].held == 0


async def test_a_larger_reservation_shrinks_to_the_charge(gates) -> None:
    store = FakeStore()
    pts = points(4)
    async with writer(store, gates) as w:
        await w.push(pts, [None] * 4, await gates[0].reserve(charge(pts) + 10_000), KEY)
        assert gates[0].held == charge(pts)
        await w.drain()


async def test_pressure_flushes_partial_buffers_so_waiters_finish() -> None:
    budget = ByteBudget(4 * 1024 * 1024, buffer_share=3 * 1024 * 1024)
    wire = WireSlots(1024 * 1024)
    store = FakeStore(delay=0.01)

    async def rec(n) -> None:
        async with PointWriter(store, "c", dims=DIMS, budget=budget, wire=wire, batch_points=500, linger_s=60.0) as w:
            for i in range(6):
                pts = points(40, i * 40, text="y" * 20_000)
                await w.push(pts, [None] * 40, await budget.reserve(charge(pts)), KEY)
            await w.drain()

    await asyncio.wait_for(asyncio.gather(*[rec(i) for i in range(8)]), 20)
    assert budget.held == 0 and wire.in_use == 0


async def test_writers_on_two_loops_share_one_budget() -> None:
    budget = ByteBudget(8 * 1024 * 1024, buffer_share=6 * 1024 * 1024)
    wire = WireSlots(2 * 1024 * 1024)

    def in_thread() -> None:
        async def go() -> None:
            store = FakeStore(delay=0.005)
            async with PointWriter(store, "c", dims=DIMS, budget=budget, wire=wire, batch_points=50, linger_s=0.05) as w:
                for i in range(8):
                    pts = points(30, i * 30)
                    await w.push(pts, [None] * 30, await budget.reserve(charge(pts)), KEY)
                await w.drain()

        asyncio.run(go())

    await asyncio.gather(asyncio.to_thread(in_thread), asyncio.to_thread(in_thread))
    assert budget.held == 0 and wire.in_use == 0


async def test_the_writer_refuses_to_open_inside_a_governed_call(gates) -> None:
    token = traffic._in_call.set(frozenset({1}))
    try:
        with pytest.raises(RuntimeError):
            async with writer(FakeStore(), gates):
                pass
    finally:
        traffic._in_call.reset(token)


async def test_flushes_in_the_store_never_exceed_the_per_record_bound(gates) -> None:
    store = FakeStore(delay=0.02)
    async with writer(store, gates, batch_points=10, inflight=2) as w:
        for i in range(12):
            await push(w, gates[0], points(10, i * 10))
        await w.drain()
    assert store.max_in_store <= 2


async def test_an_empty_push_takes_nothing_and_an_empty_drain_writes_nothing(gates) -> None:
    store = FakeStore()
    taken: list[int] = []
    real = gates[1].take

    def spy(n: int) -> object:
        taken.append(n)
        return real(n)

    gates[1].take = spy  # type: ignore[method-assign]
    async with writer(store, gates) as w:
        await w.push([], [], None, KEY)
        await w.drain()
    assert store.calls == [] and taken == []


async def test_the_flush_gives_back_the_take_it_stored_not_a_recomputed_one(gates) -> None:
    store = FakeStore(delay=0.05)
    budget, wire = gates
    async with writer(store, gates) as w:
        await push(w, budget, points(20))
        flush = asyncio.ensure_future(w.drain())
        await asyncio.sleep(0.01)
        taken = wire.in_use
        assert taken > 0
        # the store's constants change while the flush is in flight
        store.costs = WireCosts(per_point=9_999, dense_per_dim=99, sparse_per_nnz=9, payload_factor=1.0, per_key=0, text_escaped=False, per_flush=50_000)
        await flush
    assert wire.in_use == 0


async def test_the_take_counts_per_flush_once_and_the_points(gates) -> None:
    costs = WireCosts(per_point=100, dense_per_dim=4, sparse_per_nnz=9, payload_factor=0.0, per_key=0, text_escaped=False, per_flush=1_000)
    store = FakeStore(delay=0.05, costs=costs)
    wire = gates[1]
    async with writer(store, gates) as w:
        pts = points(10)
        await push(w, gates[0], pts)
        f = asyncio.ensure_future(w.drain())
        await asyncio.sleep(0.01)
        sizer = vb.PayloadSizer(costs)
        expect = vb.wire_take(store, DIMS, pts, [sizer.measure(p) for p in pts])
        assert wire.in_use == expect and expect >= 1_000 + 10 * (100 + 4 * DIMS)
        await f


async def test_rows_stay_float32_views_and_are_passed_as_they_are(gates) -> None:
    store = FakeStore()
    pts = points(5)
    async with writer(store, gates) as w:
        await push(w, gates[0], pts)
        await w.drain()
    assert all(isinstance(p.dense_vector, np.ndarray) and p.dense_vector.dtype == np.float32 for p in store.calls[0]["points"])


async def test_eight_records_stay_inside_the_budget() -> None:
    cap = 32 * 1024 * 1024
    budget = ByteBudget(cap, buffer_share=24 * 1024 * 1024)
    wire = WireSlots(8 * 1024 * 1024)
    store = FakeStore(delay=0.002)
    peak = 0

    async def rec(n) -> None:
        nonlocal peak
        async with PointWriter(store, "c", dims=DIMS, budget=budget, wire=wire, batch_points=100, linger_s=0.02) as w:
            for i in range(30):
                pts = points(50, i * 50, text="z" * 2000)
                await w.push(pts, [None] * 50, await budget.reserve(charge(pts)), KEY)
                peak = max(peak, budget.held)
            await w.drain()

    await asyncio.wait_for(asyncio.gather(*[rec(i) for i in range(8)]), 60)
    assert peak <= 24 * 1024 * 1024 + charge(points(50, text="z" * 2000))
    assert budget.held == 0 and wire.in_use == 0
    assert pw.DEFAULT_BATCH_POINTS == 500


async def test_a_store_that_builds_points_up_front_is_asked_to_and_receives_the_result(gates) -> None:
    class Builds(FakeStore):
        async def prepare_points(self, pts: list[VectorPoint]) -> list[VectorPoint]:
            self.prepared.append(len(pts))
            return [("built", p.id) for p in pts]

    store = Builds()
    async with writer(store, gates) as w:
        await push(w, gates[0], points(7))
        await w.drain()
    assert store.prepared == [7]
    assert store.calls[0]["points"][0] == ("built", "p0")


async def test_a_store_with_the_default_prepare_is_not_asked(gates) -> None:
    from app.services.vector_db.interface.vector_db import IVectorDBService

    class Default(FakeStore):
        prepare_points = IVectorDBService.prepare_points

    store = Default()
    async with writer(store, gates) as w:
        await push(w, gates[0], points(7))
        await w.drain()
    assert store.prepared == []


async def test_a_flip_between_push_and_flush_hands_only_that_flushs_documents_to_the_confirm(gates) -> None:
    # The confirm step is what removes a flush's points when the pin turned out to hold the other precision: it must be given the
    # documents of the flush that wrote them, no more and no fewer, and the flip must come out of drain as it went in.
    store = FakeStore()
    docs_a, docs_b = [f"a{i}" for i in range(3)], [f"b{i}" for i in range(4)]
    seen: list[list[str]] = []

    async def confirm(key, docs) -> None:
        seen.append(list(docs))
        if key.epoch == "e2":
            raise PrecisionFlip("the index holds other weights", delay_s=0.0)

    ka, kb = PrecisionKey("fp32", "e1", False), PrecisionKey("fp32", "e2", False)
    with pytest.raises(PrecisionFlip):
        async with writer(store, gates, confirm=confirm) as w:
            await w.push(points(3), docs_a, await gates[0].reserve(charge(points(3))), ka)
            await w.push(points(4, 10), docs_b, await gates[0].reserve(charge(points(4, 10))), kb)
            await w.drain()
    assert seen == [docs_a, docs_b]


class _BuildingStore(FakeStore):
    """A store whose class overrides ``prepare_points`` (as Qdrant over gRPC): it counts flushes that are built and not yet written."""

    def __init__(self, write_s: float = 0.05, gate: asyncio.Event | None = None) -> None:
        super().__init__()
        self.write_s = write_s
        self.gate = gate  # when set, a write is in flight until the test opens it
        self.alive = 0
        self.max_alive = 0

    async def prepare_points(self, pts: list[VectorPoint]) -> list[VectorPoint]:
        self.alive += 1
        self.max_alive = max(self.max_alive, self.alive)
        return pts

    async def upsert_points(self, **kw) -> None:
        if self.gate is not None:
            await self.gate.wait()
        await asyncio.sleep(self.write_s)
        self.alive -= 1


async def test_how_many_built_flushes_one_record_holds(gates) -> None:
    # The build runs inside the record's slot, so a record never holds more built flushes than its in-flight cap.
    store = _BuildingStore(write_s=0.05)
    async with writer(store, gates, batch_points=50, inflight=2) as w:
        for i in range(20):
            await push(w, gates[0], points(50, i * 50))
        await w.drain()
    assert store.max_alive <= 2, store.max_alive


async def test_flushes_waiting_for_their_slot_hold_no_wire_bytes_another_record_needs(gates) -> None:
    # Record A writes slowly with three flushes formed and two slots, and the gate holds exactly three flushes. A's third flush only
    # waits for a slot: if it holds wire bytes meanwhile, record B's first flush waits behind bytes nobody is sending.
    budget, _ = gates
    one_flush = vb.wire_take(_BuildingStore(), DIMS, points(100), None)
    wire = WireSlots(3 * one_flush)
    a_writes = asyncio.Event()  # A's writes stay in flight until record B is done
    slow, fast = _BuildingStore(write_s=0.0, gate=a_writes), _BuildingStore(write_s=0.0)
    a_pushed = asyncio.Event()

    async def rec_a() -> None:
        async with PointWriter(slow, "c", dims=DIMS, budget=budget, wire=wire, batch_points=100, inflight=2, linger_s=30.0) as wr:
            for i in range(3):
                await wr.push(points(100, i * 100), [None] * 100, None, KEY)
            a_pushed.set()
            await wr.drain()

    async def rec_b() -> None:
        await a_pushed.wait()
        assert await until(lambda: slow.alive == 2)  # A's two slots are writing; its third flush waits for a slot
        async with PointWriter(fast, "c", dims=DIMS, budget=budget, wire=wire, batch_points=100, inflight=1, linger_s=30.0) as wr:
            await wr.push(points(100, 0), [None] * 100, None, KEY)
            await settle(wr.drain())  # hangs (and the backstop fails it) if B waits behind bytes A's queued flush holds
        assert (fast.max_alive, fast.alive) == (1, 0) and not a_writes.is_set(), "B's flush was written while A's were still in flight"
        a_writes.set()

    await asyncio.gather(rec_a(), rec_b())
    assert wire.in_use == 0


async def test_a_built_flush_holds_the_wire_gate_for_its_built_messages_too(gates) -> None:
    # A store that builds its messages up front holds more than their wire bytes while the flush is in flight; the gate carries both,
    # and gives back exactly what it took.
    costs = WireCosts(per_point=100, dense_per_dim=4, sparse_per_nnz=9, payload_factor=1.0, per_key=0, text_escaped=False, per_flush=0,
                      built_per_point=1000, built_per_dim=8.0, built_payload_factor=3.0)
    budget, wire = gates
    seen: list[int] = []

    class Builds(_BuildingStore):
        def wire_costs(self) -> WireCosts:
            return costs

        async def upsert_points(self, **kw) -> None:
            seen.append(wire.in_use)
            await super().upsert_points(**kw)

    store = Builds(write_s=0.0)
    pts = points(20)
    sizer = vb.PayloadSizer(costs)
    sizes = [sizer.measure(p) for p in pts]
    async with writer(store, gates) as w:
        await push(w, budget, pts)
        await w.drain()
    wire_only = vb.wire_take(store, DIMS, pts, sizes)
    built = vb.built_bytes(store, pts, sizes)
    assert built >= 20 * (1000 + 8 * DIMS)
    assert seen == [wire_only + built], f"the gate held {seen}, wire bytes alone are {wire_only}"
    assert wire.in_use == 0


async def test_a_store_that_builds_nothing_charges_no_built_bytes(gates) -> None:
    store = FakeStore()
    pts = points(5)
    assert vb.built_bytes(store, pts) == 0 and vb.built_bytes(store, []) == 0


async def test_a_write_the_store_did_not_complete_is_noted_as_unconfirmed_and_fails_the_record(gates) -> None:
    from app.services.vector_db.models import VectorWriteNotCompleted

    store = FakeStore()

    async def not_completed(**kw) -> Never:
        raise VectorWriteNotCompleted("upsert", "wait_timeout")

    store.upsert_points = not_completed
    noted: list[tuple[PrecisionKey, list]] = []

    async def on_unconfirmed(key, docs) -> None:
        noted.append((key, list(docs)))

    key = PrecisionKey("fp32", "e1", False)
    docs = ["d0", "d1", "d2"]
    with pytest.raises(VectorStoreError):
        async with writer(store, gates, on_unconfirmed=on_unconfirmed) as w:
            await w.push(points(3), docs, await gates[0].reserve(charge(points(3))), key)
            await w.drain()
    assert noted == [(key, docs)]


async def test_a_write_the_store_did_not_complete_without_a_precision_notes_nothing(gates) -> None:
    from app.services.vector_db.models import VectorWriteNotCompleted

    store = FakeStore()

    async def not_completed(**kw) -> Never:
        raise VectorWriteNotCompleted("upsert", "acknowledged")

    store.upsert_points = not_completed
    noted: list = []

    async def on_unconfirmed(key, docs) -> None:
        noted.append(key)

    with pytest.raises(VectorStoreError):
        async with writer(store, gates, on_unconfirmed=on_unconfirmed) as w:
            await push(w, gates[0], points(3))
            await w.drain()
    assert noted == []


async def test_a_flush_cancelled_before_it_started_still_gives_back_its_reservation(gates) -> Never:
    # A push that completes without suspending leaves its flush task unstarted: cancelling it (the writer exits on an error) never
    # runs the flush's own cleanup, so the writer releases the reservations of flushes that did not finish.
    budget, _ = gates
    store = FakeStore()
    pts = points(10)
    with pytest.raises(RuntimeError):
        async with writer(store, gates, batch_points=10) as w:
            await w.push(pts, [None] * 10, await budget.reserve(charge(pts)), KEY)
            assert budget.held > 0 and not store.calls
            raise RuntimeError("the record failed before the flush started")
    assert budget.held == 0 and store.calls == []


async def test_the_built_messages_are_gone_before_the_wire_gate_is_given_back(gates) -> None:
    import weakref

    class Built(list):
        pass

    alive: list[bool] = []
    refs: list[weakref.ref] = []
    budget, wire = gates

    class Builds(_BuildingStore):
        async def prepare_points(self, pts: list[VectorPoint]) -> list[VectorPoint]:
            built = Built(pts)
            refs.append(weakref.ref(built))
            return built

    give = wire._give

    def give_spy(n: int) -> None:
        alive.append(refs[0]() is None)  # observed as the gate gets its bytes back: another flush may take them right after
        give(n)

    wire._give = give_spy  # type: ignore[method-assign]
    store = Builds(write_s=0.0)
    async with writer(store, gates) as w:
        await push(w, budget, points(5))
        await w.drain()
    assert alive == [True], f"the built messages were still referenced when the wire gate got its bytes back: {alive}"


async def test_the_rows_left_behind_by_a_split_push_do_not_keep_the_matrix_alive(gates) -> None:
    budget, _ = gates
    matrix = np.zeros((25, DIMS), dtype=np.float32)
    pts = [VectorPoint(id=f"p{i}", dense_vector=matrix[i], payload={"page_content": "t", "metadata": {}}) for i in range(25)]
    store = FakeStore(delay=0.05)
    async with writer(store, gates, batch_points=10, inflight=2) as w:
        await w.push(pts, [None] * 25, await budget.reserve(charge(pts)), KEY)
        assert w._chunks and all(p.dense_vector.base is None for p in w._chunks[0].points), "the points that stay hold rows of their own"
        await w.drain()
    sent = [p for c in store.calls for p in c["points"]]
    assert [len(c["points"]) for c in store.calls] == [10, 10, 5]
    # Each half is charged for its own rows only, so neither may keep the 25-row matrix alive: the sent ones have rows of their own too.
    assert all(p.dense_vector.base is None for p in sent), "a flush of a split push still views the whole matrix"
    assert budget.held == 0


async def test_a_push_that_waited_for_bytes_while_a_flush_failed_raises_and_gives_its_bytes_back(gates) -> None:
    pts_a, pts_b = points(10), points(10, 10)
    budget = ByteBudget(charge(pts_a) + charge(pts_b) // 2)  # b's bytes come only once a's flush gives its own back
    wire = gates[1]
    release = asyncio.Event()
    store = FakeStore(fail_on={1})
    real_upsert = store.upsert_points

    async def held_then_failed(**kw) -> None:
        await release.wait()
        await real_upsert(**kw)

    store.upsert_points = held_then_failed
    async with PointWriter(store, "col", dims=DIMS, budget=budget, wire=wire, batch_points=10, linger_s=30.0) as w:
        await w.push(pts_a, [None] * 10, await budget.reserve(charge(pts_a)), KEY)  # a full batch: its flush starts and waits
        pushing = asyncio.ensure_future(w.push(pts_b, [None] * 10, None, KEY))  # reserves its own bytes and waits for them
        assert await until(lambda: budget.waiting > 0)
        release.set()  # a's flush fails and gives its bytes back: b's reservation is granted after the failure
        with pytest.raises(VectorStoreError):
            await pushing
        assert w._chunks == [] and budget.held == 0, "the push after the failure buffered points no flush will ever write"
        with pytest.raises(VectorStoreError):
            await w.drain()
    assert store.sizes == [10]


async def _turns(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def test_an_exit_cancelled_again_while_it_waits_for_a_flush_still_gives_back_the_buffered_bytes(gates) -> None:
    budget, _ = gates
    entered, finish = asyncio.Event(), asyncio.Event()
    store = FakeStore()

    async def slow_to_stop(**kw) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await finish.wait()  # as a build on a thread: the flush ends only once the work under it has
            raise

    store.upsert_points = slow_to_stop

    async def record() -> None:
        async with writer(store, gates, batch_points=10) as w:
            await push(w, budget, points(10))  # a full batch: its flush starts
            await push(w, budget, points(3, 10))  # a partial tail stays buffered
            await asyncio.Event().wait()

    task = asyncio.ensure_future(record())
    await entered.wait()
    task.cancel()
    await _turns()
    task.cancel()  # a second cancellation while the exit waits for the flush
    await _turns()
    assert not task.done(), "the second cancellation ended the exit before its flush did"
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert budget.held == 0, "the buffered tail's bytes were not given back"


async def test_a_failed_flush_does_not_keep_its_built_messages_reachable_through_the_stored_failure(gates) -> None:
    import gc
    import weakref

    class Built(list):
        pass

    refs: list[weakref.ref] = []

    class Builds(_BuildingStore):
        async def prepare_points(self, pts: list[VectorPoint]) -> list[VectorPoint]:
            built = Built(pts)
            refs.append(weakref.ref(built))
            return built

        async def upsert_points(self, *, collection_name, points) -> Never:
            raise ConnectionError("store down")

    store = Builds()
    async with writer(store, gates) as w:
        await push(w, gates[0], points(5))
        with pytest.raises(VectorStoreError):
            await w.drain()
        gc.collect()
        assert refs and refs[0]() is None, "the stored failure's traceback keeps the built messages alive"


async def test_a_failed_flush_is_left_to_the_record_to_log_and_names_its_flush(gates, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    store = FakeStore(fail_on={1})
    with caplog.at_level(logging.DEBUG, logger=pw.logger.name):
        async with writer(store, gates) as w:
            await push(w, gates[0], points(5))
            with pytest.raises(VectorStoreError) as raised:
                await w.drain()
    assert raised.value.details["flush_index"] == 1
    assert [r.getMessage() for r in caplog.records if r.name == pw.logger.name] == [], "the writer logged a failure it raises"


async def test_a_write_cancelled_in_flight_when_the_record_leaves_is_noted_as_unconfirmed(gates) -> None:
    # The record fails (here: raises) while a flush of its is inside the store's write: the writer's exit cancels that flush, and the
    # store may still apply it, so its points must be noted as unconfirmed, as for a write the store stopped waiting for.
    in_write, never = asyncio.Event(), asyncio.Event()

    class Store(FakeStore):
        async def upsert_points(self, **kw) -> None:
            in_write.set()
            await never.wait()

    noted: list[tuple[PrecisionKey, list]] = []

    async def on_unconfirmed(key, docs) -> None:
        noted.append((key, list(docs)))

    key = PrecisionKey("fp32", "e1", False)
    docs = ["d0", "d1", "d2"]
    with pytest.raises(RuntimeError, match="record failed"):
        async with writer(Store(), gates, batch_points=3, on_unconfirmed=on_unconfirmed) as w:
            await w.push(points(3), docs, await gates[0].reserve(charge(points(3))), key)
            assert await until(in_write.is_set)
            raise RuntimeError("record failed")
    assert noted == [(key, docs)]


async def test_a_write_cancelled_in_flight_without_a_precision_notes_nothing(gates) -> None:
    in_write, never = asyncio.Event(), asyncio.Event()

    class Store(FakeStore):
        async def upsert_points(self, **kw) -> None:
            in_write.set()
            await never.wait()

    noted: list = []

    async def on_unconfirmed(key, docs) -> None:
        noted.append(key)

    with pytest.raises(RuntimeError):
        async with writer(Store(), gates, batch_points=3, on_unconfirmed=on_unconfirmed) as w:
            await w.push(points(3), [None] * 3, await gates[0].reserve(charge(points(3))), KEY)
            assert await until(in_write.is_set)
            raise RuntimeError("record failed")
    assert noted == []


async def test_a_flush_that_waited_for_its_wire_bytes_writes_nothing_after_a_sibling_failed(gates) -> None:
    # Two slots, wire bytes for one flush: flush 2 holds its slot and waits for the bytes flush 1 holds. Flush 1 fails; when its bytes
    # come back, flush 2 must not write (the record has failed: nothing more is written for it).
    budget, _ = gates
    pts = points(20)
    wire = WireSlots(vb.wire_take(FakeStore(), DIMS, points(10), None))
    in_write, fail_now = asyncio.Event(), asyncio.Event()

    class Store(FakeStore):
        async def upsert_points(self, **kw) -> None:
            self.sizes.append(len(kw["points"]))
            in_write.set()
            await fail_now.wait()
            raise ConnectionError("store down")

    store = Store()
    with pytest.raises(VectorStoreError):
        async with PointWriter(store, "c", dims=DIMS, budget=budget, wire=wire, batch_points=10, inflight=2, linger_s=30.0) as w:
            await w.push(pts, [None] * 20, await budget.reserve(charge(pts)), KEY)
            assert await until(in_write.is_set)
            assert await until(lambda: wire.waiting == 1)  # flush 2 holds its slot and waits for the wire bytes
            fail_now.set()
            await w.drain()
    assert store.sizes == [10], "only the first flush reached the store"
