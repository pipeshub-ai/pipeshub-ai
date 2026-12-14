"""Attacks on the point writer beyond its unit tests: waits, batch size, wire cuts, concurrent pushes, failures, cancellation.

Seeds are fresh per run unless WRITER_TEST_SEED is set; the seed is printed.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import random
from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.exceptions.indexing_exceptions import VectorStoreError
from app.modules.transformers import vector_budget as vb
from app.modules.transformers.point_writer import PointWriter, PrecisionKey
from app.services.llm_gateway.limiter import ByteBudget, WireSlots
from app.services.vector_db.models import VectorPoint, WireCosts

if TYPE_CHECKING:
    from collections.abc import Iterator

DIMS = 8
KEY = PrecisionKey(None, None, False)
SEED = int(os.environ.get("WRITER_TEST_SEED") or random.SystemRandom().randrange(1, 10**9))
print(f"WRITER_TEST_SEED={SEED}")


class Store:
    def __init__(self, delay=0.0, jitter=0.0, fail_on=None, costs=None, rnd=None, spy=None) -> None:
        self.delay, self.jitter, self.fail_on = delay, jitter, fail_on or set()
        self.rnd = rnd or random.Random(SEED)
        self.costs = costs or WireCosts(per_point=100, dense_per_dim=4, sparse_per_nnz=9, payload_factor=1.0, per_key=0, text_escaped=False, per_flush=0)
        self.calls: list[list[VectorPoint]] = []
        self.written: list[str] = []
        self.in_store = 0
        self.max_in_store = 0
        self.spy = spy
        self.seen = []

    def wire_costs(self) -> WireCosts:
        return self.costs

    async def upsert_points(self, *, collection_name, points) -> None:
        self.calls.append(list(points))
        n = len(self.calls)
        self.in_store += 1
        self.max_in_store = max(self.max_in_store, self.in_store)
        try:
            if self.spy is not None:
                self.seen.append(self.spy())
            await asyncio.sleep(self.delay + self.rnd.random() * self.jitter)
            if n in self.fail_on:
                raise ConnectionError("store down")
            self.written.extend(str(p.id) for p in points)
        finally:
            self.in_store -= 1


def pts(n: int, start: int = 0, text: str = "t", key_tag: str = "") -> list[VectorPoint]:
    return [VectorPoint(id=f"{key_tag}p{start + i}", dense_vector=np.zeros(DIMS, dtype=np.float32),
                        payload={"page_content": text, "metadata": {"k": key_tag}}) for i in range(n)]


def charge(p: list[VectorPoint]) -> int:
    return sum(vb.point_charge(x) for x in p)


@pytest.fixture
def gates() -> Iterator[tuple[ByteBudget, WireSlots]]:
    b = ByteBudget(64 * 1024 * 1024, buffer_share=48 * 1024 * 1024)
    w = WireSlots(16 * 1024 * 1024)
    yield b, w
    assert b.held == 0, "reservation leaked"
    assert w.in_use == 0, "wire bytes leaked"


# a push that must wait while nothing is in flight and the buffer holds only a partial batch must start a flush itself;
# otherwise it waits for the linger (here 30 s) or, with no linger, forever.
async def test_a_waiting_push_with_nothing_in_flight_starts_the_flush(gates) -> None:
    b, w = gates
    store = Store()
    async with PointWriter(store, "c", dims=DIMS, budget=b, wire=w, batch_points=10, inflight=1, linger_s=30.0) as wr:
        await wr.push(pts(3), [None] * 3, None, KEY)  # partial: stays buffered, nothing in flight
        assert wr._in_flight == 0 and wr._buffered == 3
        await asyncio.wait_for(wr.push(pts(25, 100), [None] * 25, None, KEY), 2)
        await wr.drain()
    assert sorted(store.written) == sorted([f"p{i}" for i in range(3)] + [f"p{i}" for i in range(100, 125)])


# flushes are cut at batch_points when it is below 500 (VECTOR_WRITE_BATCH_POINTS=200).
async def test_flushes_never_exceed_a_configured_batch_below_500(gates) -> None:
    b, w = gates
    store = Store()
    async with PointWriter(store, "c", dims=DIMS, budget=b, wire=w, batch_points=200, linger_s=30.0) as wr:
        await wr.push(pts(1000), [None] * 1000, None, KEY)  # one push larger than a flush
        await wr.drain()
    assert max(len(c) for c in store.calls) <= 200 and sum(len(c) for c in store.calls) == 1000


# the writer cuts flushes at the wire gate and never takes more than the gate for a flush of >= 50 points.
async def test_the_writer_cuts_flushes_at_the_wire_gate(gates) -> None:
    b, _ = gates
    limit = 100 * 1024  # 100 KiB gate; a point here costs 100 + 4*8 + ~30 payload bytes, so ~600 fit; with 1,000-byte text ~85
    wire = WireSlots(limit)
    taken: list[int] = []
    real = wire.take

    def spy(n: int) -> object:
        taken.append(n)
        return real(n)

    wire.take = spy  # type: ignore[method-assign]
    store = Store()
    async with PointWriter(store, "c", dims=DIMS, budget=b, wire=wire, linger_s=30.0) as wr:
        for i in range(10):
            p = pts(100, i * 100, text="x" * 1000)
            await wr.push(p, [None] * 100, None, KEY)
        await wr.drain()
    assert sum(len(c) for c in store.calls) == 1000
    assert all(len(c) < 500 for c in store.calls), [len(c) for c in store.calls]
    assert all(t <= limit for t, c in zip(taken, store.calls) if len(c) >= 50), (taken, limit)
    assert wire.in_use == 0


# many concurrent pushes per record (the record's batch semaphore is 5), random sizes, delays and key changes: each point is
# written exactly once, no flush mixes keys, at most 2 in the store, the per-record bound holds, nothing leaks.
@pytest.mark.parametrize("round_", range(3))
async def test_concurrent_pushes_with_key_changes(gates, round_) -> None:
    b, w = gates
    rnd = random.Random(SEED + round_)
    store = Store(delay=0.002, jitter=0.01, rnd=rnd)
    keys = [PrecisionKey("fp32", "e1"), PrecisionKey("fp32", "e2"), PrecisionKey("int8", "e1", True)]
    peak = 0
    biggest = 0
    async with PointWriter(store, "c", dims=DIMS, budget=b, wire=w, batch_points=40, inflight=2, linger_s=0.02) as wr:
        sem = asyncio.Semaphore(5)
        start = 0
        jobs = []
        for _ in range(60):
            n = rnd.randint(1, 60)
            k = rnd.choice(keys) if rnd.random() < 0.15 else keys[0]
            tag = f"{k.precision}{k.epoch}{int(k.fallback)}-"
            jobs.append((pts(n, start, key_tag=tag), k))
            biggest = max(biggest, n)
            start += n

        async def one(p, k) -> None:
            nonlocal peak
            async with sem:
                await asyncio.sleep(rnd.random() * 0.005)
                await wr.push(p, [None] * len(p), None, k)
                peak = max(peak, wr._buffered + wr._in_flight)

        await asyncio.gather(*[one(p, k) for p, k in jobs])
        await wr.drain()
    expected = [str(x.id) for p, _ in jobs for x in p]
    assert sorted(store.written) == sorted(expected), f"seed {SEED + round_}"
    assert len(store.written) == len(set(store.written))
    for c in store.calls:
        assert len({x.id.split("-")[0] for x in c}) == 1, "a flush mixed keys"
        assert len(c) <= 40
    assert store.max_in_store <= 2
    assert peak <= 3 * 40 + biggest


# a failure with concurrent pushes: drain raises, nothing is written after the failed flush started, nothing leaks.
async def test_failure_with_concurrent_pushes(gates) -> None:
    b, w = gates
    store = Store(delay=0.005, fail_on={2})
    with pytest.raises(VectorStoreError):
        async with PointWriter(store, "c", dims=DIMS, budget=b, wire=w, batch_points=20, inflight=1, linger_s=0.01) as wr:
            async def one(i) -> None:
                await wr.push(pts(20, i * 20), [None] * 20, None, KEY)

            await asyncio.gather(*[one(i) for i in range(30)], return_exceptions=True)
            await wr.drain()
    assert len(store.calls) == 2


# two records in different orgs (context values) interleaved: every flush sees its own record's value.
async def test_two_records_never_see_each_others_context(gates) -> None:
    b, w = gates
    org: contextvars.ContextVar[str] = contextvars.ContextVar("org", default="none")
    store = Store(delay=0.003, jitter=0.005, spy=lambda: (org.get(), None))

    async def record(name) -> None:
        org.set(name)
        async with PointWriter(store, "c", dims=DIMS, budget=b, wire=w, batch_points=10, linger_s=0.01) as wr:
            for i in range(10):
                await wr.push(pts(10, i * 10, key_tag=name), [None] * 10, None, KEY)
                await asyncio.sleep(0)
            await wr.drain()

    await asyncio.gather(asyncio.create_task(record("orgA")), asyncio.create_task(record("orgB")))
    for call, (seen_org, _) in zip(store.calls, store.seen):
        assert {x.id[:4] for x in call} == {seen_org}, "a flush ran in another record's context"


# a cancellation that lands while __aexit__ is already waiting for its cancelled flushes (double cancel) still releases the
# buffered reservations.
async def test_a_second_cancel_during_exit_still_releases(gates) -> None:
    b, w = gates
    store = Store(delay=5)

    class Stubborn(Store):
        async def upsert_points(self, *, collection_name, points) -> None:
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                await asyncio.sleep(0.2)  # a client that takes a while to unwind
                raise

    store = Stubborn()

    async def run() -> None:
        async with PointWriter(store, "c", dims=DIMS, budget=b, wire=w, batch_points=10, inflight=1, linger_s=30.0) as wr:
            for i in range(2):
                await wr.push(pts(10, i * 10), [None] * 10, None, KEY)
            await wr.push(pts(5, 50), [None] * 5, None, KEY)
            await asyncio.sleep(10)

    t = asyncio.ensure_future(run())
    await asyncio.sleep(0.05)
    t.cancel()
    await asyncio.sleep(0.05)  # __aexit__ is now inside its gather
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    await asyncio.sleep(0.5)
    assert b.held == 0, f"held {b.held} after a second cancel"


# one flush whose take is above the whole gate is granted alone, on two records at once, without a deadlock.
async def test_oversized_flushes_on_two_records_do_not_deadlock(gates) -> None:
    b, _ = gates
    wire = WireSlots(4 * 1024)  # far below one 50-point flush
    store = Store(delay=0.01)

    async def record(tag) -> None:
        async with PointWriter(store, "c", dims=DIMS, budget=b, wire=wire, batch_points=50, linger_s=0.01) as wr:
            for i in range(4):
                await wr.push(pts(50, i * 50, text="y" * 500, key_tag=tag), [None] * 50, None, KEY)
            await wr.drain()

    await asyncio.wait_for(asyncio.gather(record("a"), record("b")), 10)
    assert sum(len(c) for c in store.calls) == 400 and wire.in_use == 0


# a record whose flush failed gives back its partial buffer when the failure is recorded, before the writer exits.
async def test_exit_after_a_failure_releases_the_partial_buffer(gates) -> None:
    b, w = gates
    store = Store(delay=0.05, fail_on={1})
    with pytest.raises(VectorStoreError):
        async with PointWriter(store, "c", dims=DIMS, budget=b, wire=w, batch_points=10, inflight=1, linger_s=30.0) as wr:
            await wr.push(pts(10), [None] * 10, None, KEY)  # flush 1, fails after 50 ms
            await wr.push(pts(5, 10), [None] * 5, None, KEY)  # partial, stays buffered
            await asyncio.sleep(0.1)
            assert wr.failed and wr._buffered == 0 and b.held == 0
            await wr.drain()
