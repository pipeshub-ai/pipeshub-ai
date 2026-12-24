"""The vector byte budget and wire gate: accounting, first come first served, cancellation, two loops, size functions."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import datetime
import functools
import importlib
import inspect
import json
import logging
import pkgutil
import random
import secrets
import sys
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import app.services.vector_db as vector_db_pkg
from app.modules.transformers import vector_budget as vb
from app.services.llm_gateway import limiter
from app.services.llm_gateway.limiter import (
    ByteBudget,
    Reservation,
    ReservationHold,
    WireSlots,
)
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import VectorPoint, WireCosts
from app.services.vector_db.opensearch.opensearch import OpenSearchService
from app.services.vector_db.pgvector import writes as pgw
from app.services.vector_db.pgvector.pgvector import PgVectorService
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.qdrant.utils import QdrantUtils
from app.services.vector_db.redis.redis_vector import RedisVectorService
from tests.support import wire_points as wp
from tests.support import wire_serialisers as ws
from tests.support.log_capture import failure_line
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

MIB = 1024 * 1024


async def _until(predicate: Callable[[], bool]) -> None:
    """Yield to the loop until ``predicate()`` holds (turns of the loop, no timer); fail rather than hang if it never does."""
    for _ in range(10_000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("the condition never held")


def _run_in_threads(targets: list[Any], deadline_s: float) -> list[threading.Thread]:
    """Start each target on a daemon thread (a stalled loop must not keep the worker from exiting) and join them all
    against ONE deadline; the threads still alive after it are returned."""
    threads = [threading.Thread(target=t, daemon=True) for t in targets]
    for t in threads:
        t.start()
    end = time.monotonic() + deadline_s
    for t in threads:
        t.join(timeout=max(0.0, end - time.monotonic()))
    return [t for t in threads if t.is_alive()]


async def _waiting(gate: ByteBudget | WireSlots, n: int) -> None:
    """Until ``n`` requests are queued on ``gate``: the point every caller below needs before it goes on."""
    await _until(lambda: gate.waiting == n)


@pytest.fixture(autouse=True)
def _nothing_left_held() -> Iterator[None]:
    """Every test that touches the budget ends with nothing held and nothing on the wire."""
    vb.reset_vector_budget_for_tests(64 * MIB)
    try:
        yield
        assert vb.vector_budget().held == 0, "a test left bytes reserved"
        assert vb.wire_slots().in_use == 0, "a test left bytes on the wire gate"
    finally:  # a failed leak check must not hand the next file this override and these charged bytes
        vb.reset_vector_budget_for_tests()


# --- accounting -------------------------------------------------------------------------------------------


async def test_budget_accounting() -> None:
    b = ByteBudget(1000)
    r = await b.reserve(600)
    assert (b.held, r.nbytes) == (600, 600)
    r.resize_down(250)
    assert (b.held, r.nbytes) == (250, 250)
    part = r.split(100)
    assert (b.held, r.nbytes, part.nbytes) == (250, 150, 100)  # split moves bytes, holds the same total
    r.release()
    r.release()  # idempotent
    assert b.held == 100
    part.release()
    assert b.held == 0 and b.waiting == 0
    with pytest.raises(ValueError):
        part.resize_down(1)  # released
    r2 = await b.reserve(10)
    with pytest.raises(ValueError, match="only shrink"):
        r2.resize_down(11)  # never grows
    with pytest.raises(ValueError):
        r2.split(11)
    r2.release()
    assert (await b.reserve(0)).nbytes == 0


async def test_fifo_and_resize_down_wakes_the_head() -> None:
    b = ByteBudget(1000)
    first = await b.reserve(900)
    order: list[str] = []

    async def want(name: str, n: int) -> Reservation:
        r = await b.reserve(n)
        order.append(name)
        return r

    big = asyncio.create_task(want("big", 500))
    await _waiting(b, 1)
    small = asyncio.create_task(want("small", 50))  # would fit in the 100 left, but the head is first
    await _waiting(b, 2)
    assert order == [] and b.waiting == 2
    first.resize_down(400)  # 600 free: the head (500) goes, then the small one
    got = [await big, await small]
    assert order == ["big", "small"]
    assert b.held == 400 + 500 + 50
    for r in [first, *got]:
        r.release()
    assert b.held == 0


async def test_oversized_request_is_granted_alone_and_waits_for_empty() -> None:
    b = ByteBudget(1000, buffer_share=750)
    small = await b.reserve(10)
    big_task = asyncio.create_task(b.reserve(5000))
    await _waiting(b, 1)
    assert not big_task.done(), "an oversized grant needs an empty budget"
    small.release()
    big = await big_task
    assert b.held == 5000
    behind = asyncio.create_task(b.reserve(1))
    await _waiting(b, 1)
    assert not behind.done(), "nothing shares a budget with an oversized grant"
    big.release()
    (await behind).release()
    assert b.high_water == 5000


async def test_cancelled_waiter_leaves_nothing_and_does_not_block_the_queue() -> None:
    b = ByteBudget(100)
    held = await b.reserve(100)
    t1 = asyncio.create_task(b.reserve(60))
    await _waiting(b, 1)
    t2 = asyncio.create_task(b.reserve(30))
    await _waiting(b, 2)
    t1.cancel()
    with suppress(asyncio.CancelledError):
        await t1
    held.release()
    r2 = await settle(t2)
    assert b.held == 30 and b.waiting == 0
    r2.release()


async def test_grant_racing_a_cancel_is_given_back() -> None:
    """Both orders of a grant and a cancel: the cancel first (the delivery finds a cancelled future), and the grant first
    (the waiter's future already holds its reservation when the cancel is thrown into it)."""
    loop = asyncio.get_running_loop()
    for cancel_after_delivery in (False, True):
        b = ByteBudget(100)
        held = await b.reserve(100)
        t = asyncio.create_task(b.reserve(100))
        await _waiting(b, 1)
        held.release()  # counts the grant under the lock and schedules the delivery on the waiter's loop
        if cancel_after_delivery:
            loop.call_soon(t.cancel)  # runs right after the delivery, before the waiter resumes
        else:
            t.cancel()
        with pytest.raises(asyncio.CancelledError):
            (await t).release()  # the cancel reaches the caller in both orders; it never carries on with the grant
        await _until(lambda b=b: b.held == 0 and b.waiting == 0)
        assert b.held == 0 and b.waiting == 0, f"cancel_after_delivery={cancel_after_delivery}"


def test_the_cap_holds_across_two_event_loops() -> None:
    b = ByteBudget(1000, buffer_share=1000)
    lock = threading.Lock()
    peak = done = 0

    async def work() -> None:
        nonlocal peak, done
        r = await b.reserve(250)
        with lock:
            peak = max(peak, b.held)
        await asyncio.sleep(0.001)
        r.release()
        with lock:
            done += 1

    async def burst() -> None:
        await asyncio.gather(*(work() for _ in range(60)))

    stuck = _run_in_threads([lambda: asyncio.run(burst()) for _ in range(2)], 30)
    assert not stuck, "a loop is stuck"
    assert done == 120
    assert peak <= 1000
    assert b.held == 0 and b.waiting == 0


async def test_pressure_listener_fires_when_a_reserve_waits_and_can_be_removed() -> None:
    b = ByteBudget(100)
    seen: list[int] = []
    remove = b.add_pressure_listener(lambda: seen.append(b.waiting))
    held = await b.reserve(100)
    assert seen == []
    waiter = asyncio.create_task(b.reserve(10))
    await _waiting(b, 1)
    assert seen == [1]
    remove()
    other = asyncio.create_task(b.reserve(10))
    await _waiting(b, 2)
    assert seen == [1]
    held.release()
    (await waiter).release()
    (await other).release()


async def test_a_listener_that_raises_cancelled_error_leaves_no_waiter_behind() -> None:
    b = ByteBudget(100)
    held = await b.reserve(100)

    def listener() -> None:
        raise asyncio.CancelledError

    b.add_pressure_listener(listener)
    with pytest.raises(asyncio.CancelledError):
        await b.reserve(10)
    assert b.waiting == 0, "the abandoned request must not stay queued"
    held.release()
    assert b.held == 0
    (await b.reserve(100)).release()  # nothing was charged to a request no one owns


async def test_a_failing_listener_is_logged_as_a_classified_failure_and_the_rest_still_run(caplog: pytest.LogCaptureFixture) -> None:
    b = ByteBudget(100)
    ran: list[int] = []
    b.add_pressure_listener(lambda: 1 / 0)
    b.add_pressure_listener(lambda: ran.append(1))
    held = await b.reserve(100)
    with caplog.at_level("WARNING"):
        t = asyncio.create_task(b.reserve(10))
        await _waiting(b, 1)
    held.release()
    (await t).release()
    assert ran == [1]
    fields = failure_line(caplog.records, "byte_budget.listener_failed", "internal", logging.WARNING)
    assert fields["error_type"] == "ZeroDivisionError"


async def test_a_listener_that_gives_the_grant_away_and_then_cancels_leaves_no_bytes_held() -> None:
    """The listener frees the held bytes (which grants this very waiter, delivery pending) and then raises
    ``CancelledError``: the granted bytes must come back, not stay charged to a request no one owns."""
    b = ByteBudget(100)
    held = await b.reserve(100)

    def listener() -> None:
        held.release()
        raise asyncio.CancelledError

    b.add_pressure_listener(listener)
    with pytest.raises(asyncio.CancelledError):
        await b.reserve(10)
    await _until(lambda: b.held == 0 and b.waiting == 0)
    (await settle(b.reserve(100))).release()  # would wait for ever if 10 bytes stayed charged


async def test_a_listener_cancelled_after_a_grant_does_not_escape_the_releasing_caller() -> None:
    b = ByteBudget(100)
    held = await b.reserve(100)
    t60 = asyncio.create_task(b.reserve(60))
    await _waiting(b, 1)
    t80 = asyncio.create_task(b.reserve(80))
    await _waiting(b, 2)
    ran: list[int] = []

    def cancelled() -> None:
        raise asyncio.CancelledError

    b.add_pressure_listener(cancelled)
    b.add_pressure_listener(lambda: ran.append(1))
    held.release()  # grants the 60, leaves the 80 waiting, so the listeners run in this caller
    r60 = await settle(t60)
    assert ran, "the listeners after the cancelled one still run"
    r60.release()
    (await settle(t80)).release()
    assert b.held == 0


def test_a_grant_whose_loop_closed_before_the_delivery_ran_is_taken_back() -> None:
    b = ByteBudget(100)
    loop = asyncio.new_event_loop()
    main = asyncio.new_event_loop()
    try:
        held = main.run_until_complete(b.reserve(100))
        loop.create_task(b.reserve(10))
        loop.run_until_complete(_waiting(b, 1))
        held.release()  # decides the grant and schedules the delivery on a loop that is not running
        assert b.held == 10
        loop.close()  # the waiter is still queued on a loop that will never run again  # closes without running the delivery
        main.run_until_complete(settle(b.reserve(100))).release()  # would wait for ever if the 10 bytes stayed charged
        assert b.held == 0
    finally:
        main.close()


def test_a_grant_already_taken_back_by_a_sweep_is_not_given_back_twice() -> None:
    """Another thread's sweep takes back the grant between the grant and the failed scheduling: one refund, not two."""
    b = ByteBudget(100)
    loop = asyncio.new_event_loop()
    main = asyncio.new_event_loop()
    try:
        held = main.run_until_complete(b.reserve(100))
        loop.create_task(b.reserve(10))
        loop.run_until_complete(_waiting(b, 1))
        loop.close()  # the waiter is still queued on a loop that will never run again
        real = loop.call_soon_threadsafe

        def sweep_then_fail(callback: Callable[..., object], *args: object) -> object:
            b._reclaim_closed()  # the other thread, in the window before the scheduling is reported as failed
            return real(callback, *args)  # raises: the loop is closed

        loop.call_soon_threadsafe = sweep_then_fail  # type: ignore[method-assign]
        held.release()
        assert b.held == 0, f"the 10 bytes were refunded twice: held={b.held}"
        r = main.run_until_complete(settle(b.reserve(100)))
        assert b.held == 100
        r.release()
        assert b.held == 0
    finally:
        main.close()


async def test_a_failing_listener_does_not_break_the_budget() -> None:
    b = ByteBudget(10)
    b.add_pressure_listener(lambda: 1 / 0)
    held = await b.reserve(10)
    t = asyncio.create_task(b.reserve(5))
    await _waiting(b, 1)
    held.release()
    (await t).release()


async def test_wire_slots_gate_by_bytes_fifo_and_oversize_alone() -> None:
    w = WireSlots(100)
    order: list[str] = []

    async def use(name: str, n: int, hold: asyncio.Event) -> None:
        async with w.take(n):
            order.append(name)
            await hold.wait()

    gate_a, gate_b, gate_c = asyncio.Event(), asyncio.Event(), asyncio.Event()
    a = asyncio.create_task(use("a", 60, gate_a))
    await _until(lambda: order == ["a"])
    b = asyncio.create_task(use("b", 60, gate_b))  # 120 > 100: waits
    await _waiting(w, 1)
    c = asyncio.create_task(use("c", 10, gate_c))  # fits, but b is ahead of it
    await _waiting(w, 2)
    assert order == ["a"] and w.in_use == 60
    gate_a.set()
    await _until(lambda: order == ["a", "b", "c"])
    assert order == ["a", "b", "c"] and w.in_use == 70
    gate_b.set()
    gate_c.set()
    await asyncio.gather(a, b, c)
    assert w.in_use == 0
    gate_big = asyncio.Event()
    big = asyncio.create_task(use("big", 500, gate_big))  # larger than the gate: alone, when it is empty
    await _until(lambda: order[-1] == "big" and w.in_use == 500)
    assert order[-1] == "big" and w.in_use == 500
    gate_big.set()
    await big
    assert w.in_use == 0 and w.high_water == 500


async def test_wire_slots_return_bytes_on_error_and_cancel() -> None:
    w = WireSlots(100)
    with pytest.raises(RuntimeError):
        async with w.take(80):
            raise RuntimeError
    assert w.in_use == 0
    held = asyncio.create_task(_hold(w, 80))
    await _until(lambda: w.in_use == 80)
    waiter = asyncio.create_task(_hold(w, 80))
    await _waiting(w, 1)
    waiter.cancel()
    with suppress(asyncio.CancelledError):
        await waiter
    held.cancel()
    with suppress(asyncio.CancelledError):
        await held
    assert w.in_use == 0 and w.waiting == 0


async def _hold(w: WireSlots, n: int) -> None:
    async with w.take(n):
        await asyncio.sleep(30)


# --- shrink only, explicit hand-over ---------------------------------------------------------------------


def test_there_is_no_top_up_and_no_overdraft() -> None:
    assert not hasattr(Reservation, "top_up_nowait")
    assert not hasattr(ByteBudget, "top_up_nowait")
    source = (Path(inspect.getfile(limiter)).read_text() + Path(inspect.getfile(vb)).read_text()).lower()
    assert "overdraft" not in source and "top_up" not in source
    # no contextvar carries a reservation (it is an argument, never ambient)
    for module in (limiter, vb):
        tree = ast.parse(Path(inspect.getfile(module)).read_text())
        names = [n.id for n in ast.walk(tree) if isinstance(n, ast.Name)]
        assert not any("RESERVATION" in name and name.isupper() for name in names)


async def test_reservation_hold_put_once_take_once_release_if_never_taken() -> None:
    b = ByteBudget(100)
    hold = ReservationHold()
    assert hold.take() is None
    first = await b.reserve(40)
    hold.put(first)
    second = await b.reserve(1)
    with pytest.raises(ValueError):
        hold.put(second)  # one put only; the refused reservation stays the caller's
    second.release()
    assert hold.take() is first
    assert hold.take() is None
    first.release()
    never_taken = ReservationHold()
    never_taken.put(await b.reserve(25))
    assert b.held == 25
    never_taken.release()
    assert b.held == 0


async def test_handover_only_shrinks_for_every_shape_and_dimension() -> None:
    """The sum of point charges never exceeds batch_bytes + sparse_extra_bytes + ids_extra_bytes, so ``resize_down`` is enough."""
    seed = secrets.randbits(32)
    rng = random.Random(seed)
    for dims in (128, 384, 1536, 3072):
        for shape in ("sentence", "block", "empty"):
            for membership in (*wp.MEMBERSHIPS, "huge"):
                points = wp.make_points(rng, rng.randint(1, 40), dims, shape=shape, membership=membership)
                reserved = _reserved(points, dims)
                charge = sum(vb.point_charge(p) for p in points)
                assert charge <= reserved, f"seed {seed}: {shape} {membership} at {dims}d charges {charge} over {reserved}"
                b = ByteBudget(max(reserved, 1))
                r = await b.reserve(reserved)
                r.resize_down(charge)  # does not raise: it only shrinks
                assert b.held == charge
                r.release()


def _reserved(points: list[VectorPoint], dims: int) -> int:
    """What the caller reserves for a batch: ``batch_bytes`` plus the two ``extra_bytes`` terms, ids from the one counting function."""
    text = sum(vb._text_reserve(p) for p in points)
    ids = max(vb.membership_id_count(p.payload) for p in points)
    return (
        vb.batch_bytes(len(points), dims, text) + vb.sparse_extra_bytes(p.sparse_vector for p in points)
        + vb.ids_extra_bytes(len(points), ids)
    )


async def test_handover_without_the_ids_term_would_grow_the_reservation() -> None:
    """Mutation arm: at 128-d with 8,420 ids per point, leaving ``ids_extra_bytes`` out makes the hand-over a growth, which raises."""
    rng = random.Random(secrets.randbits(32))
    points = wp.make_points(rng, 20, 128, shape="sentence", membership="huge")
    assert vb.membership_id_count(points[0].payload) >= 8000
    text = sum(vb._text_reserve(p) for p in points)
    without = vb.batch_bytes(len(points), 128, text) + vb.sparse_extra_bytes(p.sparse_vector for p in points)
    charge = sum(vb.point_charge(p) for p in points)
    assert charge > without
    r = await ByteBudget(1 << 30).reserve(without)
    with pytest.raises(ValueError):
        r.resize_down(charge)
    r.release()


# --- reserve -> admit -> send, released before backoff ---------------------------------------------------


class _Attempts:
    """A stand-in for the embedding call's attempt loop: the order the budget contract fixes."""

    def __init__(self, budget: ByteBudget, admit_gate: asyncio.Event | None = None) -> None:
        self.budget = budget
        self.log: list[str] = []
        self.admit_gate = admit_gate

    async def attempt(self, n: int, *, fail: bool, hold: ReservationHold | None = None) -> None:
        r = await self.budget.reserve(n)  # reserve ...
        self.log.append("reserved")
        try:
            if self.admit_gate is not None:
                await self.admit_gate.wait()  # ... admit (last wait before the send) ...
            self.log.append("admitted")
            self.log.append("sent")  # ... send
            if fail:
                raise ConnectionError
        except BaseException:
            r.release()  # before any backoff or hand-back
            self.log.append("released")
            raise
        if hold is not None:
            hold.put(r)
        else:
            r.release()

    async def with_retries(self, n: int, failures: int) -> None:
        for i in range(failures + 1):
            try:
                await self.attempt(n, fail=i < failures)
                return
            except ConnectionError:
                self.log.append("backoff")
                await asyncio.sleep(0)


async def test_reserve_admit_send_and_release_before_backoff() -> None:
    b = ByteBudget(100)
    a = _Attempts(b)
    # a retry with the budget as large as one reservation completes: it never waits on its own earlier one
    await settle(a.with_retries(100, failures=2))
    assert a.log[:6] == ["reserved", "admitted", "sent", "released", "backoff", "reserved"]
    assert a.log.index("released") < a.log.index("backoff")
    assert b.held == 0
    # cancellation at reserve, at admit and at send leaves nothing held
    held = await b.reserve(100)
    waiting = asyncio.create_task(a.attempt(50, fail=False))
    await _waiting(b, 1)
    waiting.cancel()
    with suppress(asyncio.CancelledError):
        await waiting
    held.release()
    gate = asyncio.Event()
    admitting = _Attempts(b, gate)
    at_admit = asyncio.create_task(admitting.attempt(50, fail=False))
    await _until(lambda: b.held == 50)
    assert b.held == 50
    at_admit.cancel()
    with suppress(asyncio.CancelledError):
        await at_admit
    assert b.held == 0


# --- calibration and the wire gate -----------------------------------------------------------------------


@pytest.mark.timeout(180)        # 24 s on its own (tracemalloc over 16 shapes): a loaded runner passes 60 s
def test_point_charge_calibration() -> None:
    """``measured <= point_charge``, and ``<= 1.5 x`` for the sentence and block shapes with a small membership; the large
    membership (8,420 ids) only needs the lower bound, and without the ``8 * ids`` term it is far under."""
    import tracemalloc

    seed = secrets.randbits(32)
    print(f"seed {seed}")
    rng = random.Random(seed)
    wp.make_points(rng, 5, 128, shape="block", membership="large")  # warm the builders' caches outside the window
    for dims in (128, 384, 1536, 3072):
        for shape in ("sentence", "block"):
            for membership in ("small", "large"):
                tracemalloc.start()
                before = tracemalloc.get_traced_memory()[0]
                points = wp.make_points(rng, 100, dims, shape=shape, membership=membership)  # created inside the measured window
                measured = (tracemalloc.get_traced_memory()[0] - before) / len(points)
                tracemalloc.stop()
                charge = sum(vb.point_charge(p) for p in points) / len(points)
                cell = f"seed {seed}: {shape} {membership} at {dims}d measured {measured:.0f} charged {charge:.0f}"
                assert measured <= charge, cell
                if membership != "large":
                    # 1.5 from 384-d; at 128-d the fixed 4,096 B per point is 1.54-1.6 of a small sentence point (the 4,096 B per point is a fixed constant, so small points are over-reserved)
                    assert charge <= (1.5 if dims >= 384 else 1.65) * measured, cell
                if membership == "large":
                    ids = vb.membership_id_count(points[0].payload)
                    assert ids >= 500
                    # the control: without 8 * ids the charge is under what the points hold
                    assert charge - vb.ID_SLOT_BYTES * ids < measured, cell


def test_every_membership_array_is_counted_once() -> None:
    payload = {k: ["a", "b", "c"] for k in vb.ID_ARRAY_KEYS}
    assert vb.membership_id_count(payload) == 3 * len(vb.ID_ARRAY_KEYS) == 15
    assert vb.membership_id_count({"pathIds": None, "page_content": "x"}) == 0
    assert vb.ids_extra_bytes(10, 15) == 8 * 10 * 15


# --- the wire gate, per store ----------------------------------------------------------------

def _store(cls: type, **attrs: object) -> Any:  # noqa: ANN401
    """A provider object without a connection: ``wire_costs`` reads no connection state."""
    obj = object.__new__(cls)
    obj.__dict__.update(attrs)
    return obj


def _stores() -> dict:
    return {
        "qdrant-grpc": _store(QdrantService, _client_kwargs={"prefer_grpc": True}, _client_override=None),
        "qdrant-rest": _store(QdrantService, _client_kwargs={"prefer_grpc": False}, _client_override=None),
        "opensearch": _store(OpenSearchService),
        "redis32": _store(RedisVectorService, _dense_dtype="FLOAT32"),
        "redis16": _store(RedisVectorService, _dense_dtype="FLOAT16"),
        "pgvector": _store(PgVectorService),
    }


async def _client_bytes(name: str, points: list[VectorPoint]) -> int:
    """What the store's client library emits for ``points``."""
    if name == "qdrant-grpc":
        return ws.grpc_request_bytes(points)
    if name == "qdrant-rest":
        return await ws.rest_request_bytes(points)
    if name == "opensearch":
        return await ws.opensearch_request_bytes(points)
    if name == "redis32":
        return ws.redis_request_bytes(points, "FLOAT32")
    if name == "redis16":
        return ws.redis_request_bytes(points, "FLOAT16")
    return ws.pg_request_bytes(points)


def test_wire_costs_per_store() -> None:
    assert {n: s.wire_costs() for n, s in _stores().items()} == {
        "qdrant-grpc": WireCosts(192, 4, 9, 1.25, 0, False, 0, built_per_point=2048, built_per_dim=8.0, built_payload_factor=3.0),
        "qdrant-rest": WireCosts(96, 25, 36, 1.0, 0, True, 0),
        "opensearch": WireCosts(208, 25, 0, 1.0, 0, True, 0),
        "redis32": WireCosts(320, 4, 0, 1.0, 24, False, 0),
        "redis16": WireCosts(320, 2, 0, 1.0, 24, False, 0),
        # per_flush: the upsert statements' text, measured (MEM-V2 V1.3 added the memory columns' four unnest arrays: 9642 -> 10512; V1.4 the said time: -> 10646)
        "pgvector": WireCosts(256, 13, 20, 1.0, 0, False, 10646),
    }
    assert IVectorDBService.wire_costs(object.__new__(QdrantService)) == WireCosts(320, 25, 36, 1.25, 24, True, 16_384)


def test_wire_bytes_is_an_integer_rounded_up() -> None:
    p = VectorPoint(id="x", dense_vector=[0.5] * 3, payload={"page_content": "t"})
    c = WireCosts(10, 1.5, 0, 1.0, 0, False, 0)
    z = vb.PayloadSizer(c).measure(p)
    got = vb.wire_bytes(c, p, z)
    assert isinstance(got, int) and got == 10 + 5 + 0 + z.payload_bytes + 1  # 4.5 dense bytes round up


def _grid(rng: random.Random) -> Iterator[tuple[str, list[VectorPoint]]]:
    for shape in ("sentence", "block", "empty"):
        for text in ("ascii", "accented", "cjk", "emoji", "ctrl", "mixed"):
            if shape == "empty" and text != "ascii":
                continue
            for membership in wp.MEMBERSHIPS:
                for n in (8, 1):
                    built = wp.make_points(rng, n, 128, shape=shape, text_kind=text, membership=membership)  # the builders run once a cell
                    for dims in (128, 384, 1536, 3072):
                        yield f"{shape}/{text}/{membership}/{dims}d/n={n}", wp.respread(rng, built, n, dims)
    for membership in ("small", "scope"):  # the many-keys shape: 60 short metadata keys
        for dims in (128, 1536):
            yield f"many-keys/{membership}/{dims}d", wp.make_points(rng, 8, dims, shape="sentence", membership=membership, many_keys=60)


async def test_wire_bytes_bound_client_bodies_per_store() -> None:
    """``measured <= sum(wire_bytes) <= 1.5 x measured``, measured as the body the client library emits."""
    seed = secrets.randbits(32)
    print(f"seed {seed}")
    rng = random.Random(seed)
    stores = _stores()
    breaches: list[str] = []
    for cell, points in _grid(rng):
        assert not list(wp.guard_metadata_types(points)), cell
        for name, store in stores.items():
            if name == "pgvector" and vb.membership_id_count(points[0].payload) > 20:
                continue  # asserted for memberships of at most 20 ids; a one-point flush is in the grid since ``per_flush``
            take = vb.wire_take(store, len(points[0].dense_vector), points)
            measured = await _client_bytes(name, points)
            if not measured <= take <= 1.5 * measured:
                breaches.append(f"{name} {cell}: take {take} measured {measured} ratio {take / measured:.2f}")
    assert not breaches, f"seed {seed}: {len(breaches)} breaches, first: " + "; ".join(breaches[:8])


async def test_lowered_constants_break_the_bound() -> None:
    """Mutation arms: dropped payload term (gRPC sentence), older Redis constants (many keys), older OpenSearch constants."""
    rng = random.Random(secrets.randbits(32))
    stores = _stores()
    pts = wp.make_points(rng, 8, 384, shape="sentence", membership="scope")
    measured = await _client_bytes("qdrant-grpc", pts)
    no_payload = WireCosts(192, 4, 9, 0.0, 0, False, 0)
    assert sum(vb.wire_bytes(no_payload, p, vb.PayloadSizer(no_payload).measure(p)) for p in pts) < measured
    many = wp.make_points(rng, 8, 128, shape="sentence", membership="small", many_keys=60)
    old_redis = WireCosts(256, 4, 0, 1.25, 0, False, 0)
    assert sum(vb.wire_bytes(old_redis, p, vb.PayloadSizer(old_redis).measure(p)) for p in many) < await _client_bytes("redis32", many)
    blocks = wp.make_points(rng, 8, 128, shape="block", membership="small")
    old_os = WireCosts(160, 42, 0, 6.0, 0, True, 0)  # 42 B per dimension, text counted six times
    assert sum(vb.wire_bytes(old_os, p, vb.PayloadSizer(old_os).measure(p)) for p in blocks) > 1.5 * await _client_bytes("opensearch", blocks)
    assert stores["opensearch"].wire_costs().dense_per_dim == 25


def test_builder_metadata_value_types() -> None:
    rng = random.Random(secrets.randbits(32))
    assert not list(wp.guard_metadata_types(wp.make_points(rng, 10, 128, membership="scope")))
    bad = wp.make_points(rng, 1, 128)
    bad[0].payload["metadata"]["scores"] = [0.1, 0.2]
    bad[0].payload["pathIds"] = [1, 2]
    found = list(wp.guard_metadata_types(bad))
    assert any("scores" in f for f in found) and any("pathIds" in f for f in found)


#: Modules of ``app.services.vector_db`` that may fail to import (an optional client library); none today.
_OPTIONAL_MODULES: frozenset[str] = frozenset()


def _store_classes() -> set[type]:
    found: set[type] = set()
    for mod in pkgutil.walk_packages(vector_db_pkg.__path__, vector_db_pkg.__name__ + "."):
        try:
            importlib.import_module(mod.name)
        except ImportError as e:  # a store module that cannot be imported would hide an uncalibrated store
            if mod.name not in _OPTIONAL_MODULES:
                raise AssertionError(f"{mod.name} cannot be imported ({e}); list it in _OPTIONAL_MODULES if its client is optional") from e
    stack = [IVectorDBService]
    while stack:
        for sub in stack.pop().__subclasses__():
            stack.append(sub)
            if not inspect.isabstract(sub) and sub.__module__.startswith(vector_db_pkg.__name__):
                found.add(sub)
    return found


def _uncalibrated(classes: set[type], grid: dict) -> list[str]:
    covered = {type(s) for s in grid.values()}
    out = []
    for cls in sorted(classes, key=lambda c: c.__name__):
        if cls.wire_costs is IVectorDBService.wire_costs:
            out.append(f"{cls.__name__} does not override wire_costs")
        elif cls not in covered:
            out.append(f"{cls.__name__} is not in the calibration grid")
    return out


def test_every_store_is_calibrated() -> None:
    classes = _store_classes()
    assert {QdrantService, OpenSearchService, RedisVectorService, PgVectorService} <= classes
    assert _uncalibrated(classes, _stores()) == []
    # negative control: a store without an override fails the check
    class _Fresh(IVectorDBService):
        pass

    assert _uncalibrated(classes | {_Fresh}, _stores()) == ["_Fresh does not override wire_costs"]
    # each transport and each dtype is a grid entry of its own
    grid = _stores()
    assert {k for k in grid if k.startswith("qdrant")} == {"qdrant-grpc", "qdrant-rest"} and {"redis32", "redis16"} <= set(grid)


def test_the_coverage_walk_fails_on_a_module_that_cannot_be_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    real = importlib.import_module

    def broken(name: str, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
        if name.endswith("pgvector.pgvector"):
            raise ImportError("No module named 'a_missing_client'")
        return real(name, *a, **kw)

    monkeypatch.setattr(importlib, "import_module", broken)
    with pytest.raises(AssertionError, match="cannot be imported"):
        _store_classes()
    monkeypatch.setattr(sys.modules[__name__], "_OPTIONAL_MODULES", frozenset({"app.services.vector_db.pgvector.pgvector"}))
    _store_classes()  # named explicitly as optional: allowed


def _sized_json(payload: dict) -> int:
    return len(json.dumps({k: v for k, v in payload.items() if k != "page_content"}, default=str))


def test_payload_sizer_is_exact() -> None:
    rng = random.Random(secrets.randbits(32))
    sizer = vb.PayloadSizer(_stores()["opensearch"].wire_costs())
    for cell, points in _grid(rng):
        for p in points:
            assert sizer.measure(p).payload_bytes == _sized_json(p.payload), cell
    # arrays replaced mid-batch
    pts = wp.make_points(rng, 6, 128, membership="large")
    for i, p in enumerate(pts):
        if i % 2:
            p.payload["recordGroupIds"] = [f"g{j}" for j in range(i)]
        assert sizer.measure(p).payload_bytes == _sized_json(p.payload)
    # no arrays and only arrays
    for payload in ({"page_content": "t"}, {"connectorIds": ["a"], "page_content": "t"}, {"x": 1, "pathIds": []}):
        assert sizer.measure(VectorPoint(id="i", payload=payload)).payload_bytes == _sized_json(payload)


def test_payload_sizer_copies_and_survives_non_json() -> None:
    import decimal
    import enum

    class Color(enum.Enum):
        RED = 1

    sizer = vb.PayloadSizer(_stores()["qdrant-grpc"].wire_costs())
    shared = ["a", "b", "c"]
    first = VectorPoint(id="1", payload={"recordGroupIds": shared, "page_content": "t"})
    assert sizer.measure(first).payload_bytes == _sized_json(first.payload)
    shared.append("dddd")  # mutated in place after it was sized
    second = VectorPoint(id="2", payload={"recordGroupIds": shared, "page_content": "t"})
    assert sizer.measure(second).payload_bytes == _sized_json(second.payload)
    shared[0] = "zzzzzz"  # an element replaced
    third = VectorPoint(id="3", payload={"recordGroupIds": shared, "page_content": "t"})
    assert sizer.measure(third).payload_bytes == _sized_json(third.payload)
    odd = {"metadata": {"when": datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC), "id": uuid.UUID(int=5), "d": decimal.Decimal("1.5"), "n": np.int64(3),
                        "b": b"xy", "s": {1}, "c": Color.RED}, "page_content": "t"}
    assert sizer.measure(VectorPoint(id="4", payload=odd)).payload_bytes == _sized_json(odd)


def test_payload_sizer_never_serves_a_stale_size_for_arrays_that_are_not_str_lists() -> None:
    import decimal

    sizer = vb.PayloadSizer(_stores()["qdrant-grpc"].wire_costs())

    def size(arr: list[Any]) -> int:
        p = {"recordGroupIds": arr, "page_content": "t"}
        return sizer.measure(VectorPoint(id="x", payload=p)).payload_bytes - _sized_json(p)

    assert size([1, 2]) == 0 and size([1.0, 2.0]) == 0  # equal, encoded differently
    assert size([True, False]) == 0 and size([1, 0]) == 0
    nested = [[1], [2]]
    assert size(nested) == 0
    nested[0].append(99)  # a nested list mutated in place
    assert size(nested) == 0
    assert size([decimal.Decimal("1.5"), np.int64(3), {1}]) == 0
    assert size([np.int64(3), np.int64(4), float("inf")]) == 0  # comparing with the cached one would raise TypeError


def test_payload_sizer_does_not_encode_a_cached_500_id_array_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Counted, not timed: a point whose id array equals the cached copy costs no JSON encoding of that array."""
    rng = random.Random(1)
    pts = wp.make_points(rng, 1, 128, membership="large")
    ids = [uuid.UUID(int=rng.getrandbits(128)).hex for _ in range(500)]
    pts[0].payload["recordGroupIds"] = ids
    sizer = vb.PayloadSizer(_stores()["opensearch"].wire_costs())
    sizer.measure(pts[0])  # warm: the array is cached
    encoded: list[int] = []
    real = vb._json_len
    monkeypatch.setattr(vb, "_json_len", lambda v: (encoded.append(len(v)) if isinstance(v, list) else None) or real(v))
    for _ in range(50):
        sizer.measure(pts[0])
    assert 500 not in encoded, "a cache hit must not encode the 500 ids again"
    pts[0].payload["recordGroupIds"] = [*ids[:-1], "changed"]
    sizer.measure(pts[0])
    assert encoded.count(500) == 1, "control: an array that differs from the cached one is encoded once"


def test_wire_gate_formula() -> None:
    stores = _stores()
    gate64 = 16 * MIB  # 0.25 x the 64 MiB floor
    assert vb.flush_points(stores["qdrant-grpc"], 3072, gate64) == 429  # the built messages are on the gate too (3.0 KiB + 12 B per dim of wire and built bytes)
    assert vb.flush_points(stores["pgvector"], 3072, gate64) == 417
    assert vb.flush_points(stores["qdrant-rest"], 3072, gate64) == 218
    assert vb.flush_points(stores["opensearch"], 3072, gate64) == 217
    assert vb.flush_points(stores["opensearch"], 3072, 1024) == 50  # the floor: even a tiny gate lets 50 points through
    assert vb.flush_points(stores["redis32"], 128, 1 << 40) == 500  # the ceiling


def test_per_flush_is_charged_once_per_flush_and_never_for_an_empty_one() -> None:
    stores = _stores()
    rng = random.Random(7)
    pg = stores["pgvector"]
    costs = pg.wire_costs()
    assert costs.per_flush == 10646 == 736 + 2 * max(len(pgw._INSERT_NEW.encode()), len(pgw._UPDATE_OLD.encode()))
    assert {n: s.wire_costs().per_flush for n, s in stores.items() if n != "pgvector"} == dict.fromkeys(stores.keys() - {"pgvector"}, 0)
    one = wp.make_points(rng, 1, 128, shape="empty", membership="none")
    many = wp.make_points(rng, 9, 128, shape="empty", membership="none")
    sizes = vb.PayloadSizer(costs)
    each = [vb.wire_bytes(costs, p, sizes.measure(p)) for p in many]
    assert vb.wire_take(pg, 128, []) == 0, "an empty flush takes nothing, not even per_flush"
    assert vb.wire_take(pg, 128, one) == costs.per_flush + vb.wire_bytes(costs, one[0], vb.PayloadSizer(costs).measure(one[0]))
    assert vb.wire_take(pg, 128, many) == costs.per_flush + sum(each), "once per flush, not once per point"
    # the cut starts its running total at per_flush: a gate of per_flush + the first k points' bytes admits exactly k (never fewer than 50)
    big = wp.make_points(rng, 120, 128, shape="empty", membership="none")
    big_sizes = [vb.PayloadSizer(costs).measure(p) for p in big]
    per = [vb.wire_bytes(costs, p, z) for p, z in zip(big, big_sizes, strict=True)]
    gate = costs.per_flush + sum(per[:60])
    assert vb.cut_flush(pg, 128, big, gate) == 60
    assert vb.cut_flush(pg, 128, big, gate - 1) == 59
    assert vb.flush_points(pg, 3072, 16 * MIB) == 417
    assert vb.flush_points(pg, 3072, 40192 * 100 + costs.per_flush) == 100  # the gate's own per_flush comes off first
    assert vb.flush_points(pg, 3072, 40192 * 100 + costs.per_flush - 1) == 99


def test_undersized_reaches_per_flush_through_wire_take() -> None:
    pg = _stores()["pgvector"]
    pts = wp.make_points(random.Random(3), 50, 128, shape="empty", membership="none")
    flush = vb.wire_take(pg, 128, pts[: vb.cut_flush(pg, 128, pts, 1 << 40)])
    batch_only = vb.batch_bytes(50, 128, sum(vb._text_reserve(p) for p in pts))
    need = flush + batch_only + vb.SPARSE_BYTES_PER_NNZ * sum(vb._nnz(p.sparse_vector) for p in pts) + vb.ids_extra_bytes(50, max(vb.membership_id_count(p.payload or {}) for p in pts))
    # 50 points are always admitted (the floor), so the flush does not change with the capacity searched
    assert not vb.undersized(need, pg, 128, pts)
    assert vb.undersized(need - 1, pg, 128, pts)
    assert flush >= pg.wire_costs().per_flush


async def test_wire_gate_shares_bytes_across_stores_and_dimensions() -> None:
    gate = WireSlots(16 * MIB)
    stores = _stores()
    rng = random.Random(secrets.randbits(32))
    pairs = [("qdrant-grpc", 3072), ("opensearch", 3072), ("redis32", 384), ("pgvector", 1536)]
    flushes = []
    for name, dims in pairs:
        pts = wp.make_points(rng, vb.flush_points(stores[name], dims, 16 * MIB), dims, shape="sentence")
        pts = pts[: vb.cut_flush(stores[name], dims, pts, 16 * MIB)]
        flushes.append(vb.wire_take(stores[name], dims, pts))
    peak = 0
    lock = threading.Lock()

    async def go(n: int) -> None:
        nonlocal peak
        async with gate.take(n):
            with lock:
                peak = max(peak, gate.in_use)
            await asyncio.sleep(0)

    await asyncio.gather(*(go(n) for n in flushes * 6))
    assert peak <= 16 * MIB, "four (store, dimension) pairs must share the gate by bytes, never take 100% each"
    assert gate.in_use == 0


async def test_a_take_above_the_gate_is_granted_only_when_empty() -> None:
    gate = WireSlots(100)
    async with gate.take(10):
        big = asyncio.create_task(_enter(gate, 300))
        await _waiting(gate, 1)
        assert not big.done()
    await big
    assert gate.high_water == 300


async def _enter(gate: WireSlots, n: int) -> None:
    async with gate.take(n):
        pass


async def test_flush_cut_never_exceeds_gate() -> None:
    seed = secrets.randbits(32)
    rng = random.Random(seed)
    stores = _stores()
    gate = 64 * MIB // 4  # the 64 MiB floor's gate
    cuts: dict[str, int] = {}
    for text in ("ascii", "cjk", "mixed"):
        for shape in ("sentence", "block"):
            # 50 built, spread to 500 with an id and a dense row each: the document builders are most of this test's cost
            pts = wp.respread(rng, wp.make_points(rng, 50, 3072, shape=shape, text_kind=text, membership="small"), 500, 3072)
            for name, store in stores.items():
                cut = vb.cut_flush(store, 3072, pts, gate)
                assert vb.MIN_FLUSH_POINTS <= cut <= vb.flush_points(store, 3072, gate)
                measured = await _client_bytes(name, pts[:cut])
                assert measured <= gate, f"seed {seed}: {name} {shape} {text}: {cut} points are {measured} B over the {gate} B gate"
                if shape == "sentence" and text == "ascii":
                    cuts[name] = cut
    assert cuts["redis32"] == 500 and abs(cuts["qdrant-grpc"] - 385) <= 16, cuts  # gRPC: built messages count, so about 380 at 3,072-d
    assert abs(cuts["opensearch"] - 215) <= 3 and abs(cuts["qdrant-rest"] - 212) <= 3 and abs(cuts["pgvector"] - 401) <= 4, cuts
    # never fewer than 50, even when 50 points are still over the gate (they go alone)
    huge = wp.make_points(rng, 120, 3072, shape="block", text_kind="cjk")
    assert vb.cut_flush(stores["opensearch"], 3072, huge, 4096) == 50
    assert vb.cut_flush(stores["opensearch"], 3072, huge[:7], 4096) == 7


def test_undersized_capacity_is_reported() -> None:
    rng = random.Random(secrets.randbits(32))
    st = _stores()["opensearch"]
    batch = wp.make_points(rng, 500, 3072, shape="sentence")
    assert vb.undersized(8 * MIB, st, 3072, batch)
    assert not vb.undersized(1024 * MIB, st, 3072, batch)


# --- adversarial wire cells, text kinds the charge must cover, the gate under three loops, a property arm ------------

_ADVERSARIAL: dict[str, Any] = {
    "numeric16": lambda r, d: wp.numeric_metadata(r, wp.make_points(r, 1, d, shape="empty", membership="none")),
    "numeric16-sentence": lambda r, d: wp.numeric_metadata(r, wp.make_points(r, 8, d, shape="sentence", membership="small")),
    "manykeys60": lambda r, d: wp.add_keys(wp.make_points(r, 8, d, shape="sentence", membership="small"), 60),
    "manykeys200": lambda r, d: wp.add_keys(wp.make_points(r, 1, d, shape="empty", membership="none"), 200),
    "sparse-near-2e32": lambda r, d: wp.wide_sparse(r, wp.make_points(r, 8, d, shape="block", membership="small"), 2**32 - 2**20),
    "sparse-near-0": lambda r, d: wp.wide_sparse(r, wp.make_points(r, 8, d, shape="block", membership="small"), 0),
    "ids552": lambda r, d: wp.with_membership(r, wp.make_points(r, 4, d, shape="sentence", membership="scope"), 552),
    "ids8420": lambda r, d: wp.with_membership(r, wp.make_points(r, 4, d, shape="sentence", membership="scope"), 8420),
    "ids50000": lambda r, d: wp.with_membership(r, wp.make_points(r, 2, d, shape="sentence", membership="scope"), 50000),
    "cyrillic-block": lambda r, d: wp.make_points(r, 4, d, shape="block", text_kind="cyr", membership="small"),
    "u2028-block": lambda r, d: wp.make_points(r, 4, d, shape="block", text_kind="u2028", membership="small"),
}


@pytest.mark.parametrize("dims", [128, 1536])
@pytest.mark.parametrize("cell", sorted(_ADVERSARIAL))
async def test_wire_bound_holds_on_adversarial_cells(cell: str, dims: int) -> None:
    """``measured <= take`` for every store (and ``take <= 1.5 x measured`` outside pgvector's tiny or large-membership points)."""
    seed = secrets.randbits(32)
    rng = random.Random(seed)
    points = _ADVERSARIAL[cell](rng, dims)
    breaches = []
    for name, store in _stores().items():
        take = vb.wire_take(store, dims, points)
        measured = await _client_bytes(name, points)
        pg_exempt = name == "pgvector" and vb.membership_id_count(points[0].payload) > 20
        upper_ok = take <= 1.5 * measured or pg_exempt or (name == "pgvector" and cell.startswith("ids"))
        if take < measured or not upper_ok:
            breaches.append(f"{name}: take {take} measured {measured} ratio {take / measured:.2f}")
    assert not breaches, f"seed {seed}: {cell} at {dims}d: " + "; ".join(breaches)


@pytest.mark.parametrize("dims", [1, 2, 4, 8, 16, 32])
async def test_the_take_covers_the_client_body_of_points_with_very_few_dimensions(dims: int) -> None:
    """The fixed allowance of each store covers its own framing, not only the dense slack of a real embedding size."""
    rng = random.Random(secrets.randbits(32))
    breaches = []
    for shape in ("empty", "sentence"):
        for n in (1, 8):
            points = wp.make_points(rng, n, dims, shape=shape, membership="none")
            for name, store in _stores().items():
                take, measured = vb.wire_take(store, dims, points), await _client_bytes(name, points)
                if take < measured:
                    breaches.append(f"{name} {shape} n={n}: take {take} < measured {measured}")
    assert not breaches, f"{dims}d: " + "; ".join(breaches)


def test_the_protos_built_for_a_flush_are_no_larger_than_the_wire_take_that_is_held_over_them() -> None:
    """``prepare_points`` keeps a flush's protos until the upsert returns; the caller holds ``wire_take`` bytes of the wire gate over them."""
    rng = random.Random(secrets.randbits(32))
    points = [dataclasses.replace(p, dense_vector=np.asarray(p.dense_vector, dtype=np.float32)) for p in wp.make_points(rng, 500, 3072, shape="sentence", membership="small")]
    built = QdrantUtils.vector_points_to_grpc(points)
    assert sum(p.ByteSize() for p in built) <= vb.wire_take(_stores()["qdrant-grpc"], 3072, points)


_ONE_POINT_SHAPES = ("empty", "sentence", "block")


async def test_pgvector_one_point_flush_is_bounded_with_the_statement_cache_off() -> None:
    """Fixed regression cell of the numeric-metadata point (seed 1066327903, 128-d), and a one-point grid, against the client's
    statement bytes with its cache off."""
    pg = _stores()["pgvector"]
    short = []
    cells = [("numeric16-128-s1066327903", wp.numeric_metadata(random.Random(1066327903), wp.make_points(random.Random(1066327903), 1, 128, shape="empty", membership="none")))]
    rng = random.Random(secrets.randbits(32))
    for dims in (128, 384, 1536):
        for shape in _ONE_POINT_SHAPES:
            cells.extend((f"{shape}-{m}-{dims}", wp.make_points(rng, 1, dims, shape=shape, membership=m)) for m in ("none", "small", "scope"))
    for name, points in cells:
        measured = await _client_bytes("pgvector", points)
        take = vb.wire_take(pg, len(points[0].dense_vector), points)
        if not measured <= take <= 1.5 * measured:
            short.append(f"{name}: take {take} measured {measured}")
    assert not short, "; ".join(short)


@pytest.mark.parametrize("per_flush", [576, 0])
async def test_a_smaller_per_flush_leaves_one_point_flushes_short(per_flush: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation arms: the old fixed 576 B (no statement text) and 0 must each fail the one-point bound."""
    pg = _stores()["pgvector"]
    real = pg.wire_costs()
    monkeypatch.setattr(type(pg), "wire_costs", lambda self: dataclasses.replace(real, per_flush=per_flush))
    rng = random.Random(1066327903)
    points = wp.numeric_metadata(rng, wp.make_points(rng, 1, 128, shape="empty", membership="none"))
    assert vb.wire_take(pg, 128, points) < await _client_bytes("pgvector", points)


def _charge_cells() -> list[Any]:
    kinds = ("ascii", "accented", "cyr", "cjk", "emoji", "ctrl", "u2028", "mixed")
    return [pytest.param(shape, kind, dims, id=f"{shape}-{kind}-{dims}") for shape in ("sentence", "block") for kind in kinds for dims in (128, 3072)]


@pytest.mark.parametrize(("shape", "kind", "dims"), _charge_cells())
def test_point_charge_covers_the_memory_of_every_text_kind(shape: str, kind: str, dims: int) -> None:
    """``point_charge >= measured`` for every text kind, with a UTF-8 copy cached on each text before the window closes."""
    import tracemalloc

    rng = random.Random(20261206)
    for k in wp.TEXTS:  # warm the builders' caches outside the measured window
        wp.make_points(rng, 3, 128, shape="block", text_kind=k, membership="small")
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    points = wp.make_points(rng, 60, dims, shape=shape, text_kind=kind, membership="small")
    for p in points:
        _cache_utf8(p.payload["page_content"])  # what protobuf and the REST client do on the way out
    measured = (tracemalloc.get_traced_memory()[0] - before) / len(points)
    tracemalloc.stop()
    charge = sum(vb.point_charge(p) for p in points) / len(points)
    assert charge >= measured, f"{shape} {kind} at {dims}d: charged {charge:.0f}, holds {measured:.0f} ({charge / measured:.2f})"


@pytest.mark.timeout(60)
@pytest.mark.parametrize("seed", [11, 4242])
def test_byte_gates_under_three_loops_with_cancels_and_resizes(seed: int) -> None:
    """Three event loops hammer one ``ByteBudget`` and one ``WireSlots`` with random sizes, cancels, errors, ``resize_down`` and
    ``split``: the limit is never passed except by one oversized grant alone, and everything returns to zero."""
    limit = 1000
    budget = ByteBudget(limit * 4 // 3, buffer_share=limit)
    wire = WireSlots(limit)
    lock = threading.Lock()
    violations: list[str] = []

    def check(gate: object, used: int, n: int) -> None:
        if used > limit and used != n:
            violations.append(f"{type(gate).__name__} in use {used} with a grant of {n}")

    async def one(rng: random.Random) -> None:
        n = rng.randint(1, 300) if rng.random() >= 0.05 else limit + rng.randint(1, 500)
        if rng.random() < 0.5:
            t = asyncio.ensure_future(budget.reserve(n))
            if rng.random() < 0.3:
                await asyncio.sleep(rng.random() * 0.002)
                t.cancel()
            try:
                r = await t
            except asyncio.CancelledError:
                return
            with lock:
                check(budget, budget.held, n)
            await asyncio.sleep(rng.random() * 0.002)
            if rng.random() < 0.5 and n > 2:
                r.resize_down(rng.randint(0, n))
            if rng.random() < 0.3 and r.nbytes > 1:
                part = r.split(rng.randint(0, r.nbytes))
                await asyncio.sleep(0)
                part.release()
            r.release()
            r.release()
            return

        async def use() -> None:
            async with wire.take(n):
                with lock:
                    check(wire, wire.in_use, n)
                await asyncio.sleep(rng.random() * 0.002)
                if rng.random() < 0.1:
                    raise RuntimeError("flush failed")

        t = asyncio.ensure_future(use())
        if rng.random() < 0.3:
            await asyncio.sleep(rng.random() * 0.002)
            t.cancel()
        with suppress(asyncio.CancelledError, RuntimeError):
            await t

    def run_loop(s: int) -> None:
        rng = random.Random(s)

        async def go() -> None:
            await asyncio.gather(*(one(random.Random(rng.getrandbits(32))) for _ in range(1500)))

        asyncio.run(go())

    seeds = random.Random(seed)
    stuck = _run_in_threads([functools.partial(run_loop, seeds.getrandbits(32)) for _ in range(3)], 40)
    assert not stuck, "a loop is stuck"
    assert not violations, violations[:5]
    assert (budget.held, wire.in_use, budget.waiting, wire.waiting) == (0, 0, 0, 0)


_json_scalars = st.one_of(
    st.none(), st.booleans(), st.integers(-(10**20), 10**20), st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=12), st.binary(max_size=4), st.decimals(allow_nan=False, allow_infinity=False),
    st.uuids(), st.datetimes(timezones=st.just(datetime.UTC)), st.frozensets(st.integers(0, 5), max_size=3),
)
_values = st.recursive(_json_scalars, lambda c: st.one_of(st.lists(c, max_size=4), st.dictionaries(st.text(max_size=4), c, max_size=3)), max_leaves=8)
# the same 0/1 values written as int, float or bool compare equal and encode differently, so a cache that compares by value collides
_styled = st.builds(lambda bits, kind: [kind(b) for b in bits], st.lists(st.integers(0, 1), max_size=4), st.sampled_from([int, float, bool, str]))
_arrays = st.one_of(_styled, st.lists(st.one_of(st.text(max_size=8), _json_scalars), max_size=5))


@settings(derandomize=True, deadline=None, max_examples=150, database=None, suppress_health_check=list(HealthCheck))
@given(
    payloads=st.lists(
        st.fixed_dictionaries(
            {"metadata": st.dictionaries(st.text(max_size=5), _values, max_size=4), "recordGroupIds": _arrays},
            optional=dict.fromkeys([k for k in vb.ID_ARRAY_KEYS if k != "recordGroupIds"], _arrays),
        ),
        min_size=2, max_size=8,
    ),
    mutate=st.lists(st.tuples(st.integers(0, 5), st.sampled_from(vb.ID_ARRAY_KEYS), st.text(max_size=5)), max_size=4),
)
def test_payload_sizer_property_matches_json_dumps(payloads: list[dict], mutate: list[tuple[int, str, str]]) -> None:
    """One sizer over a batch of random payloads (any value type, arrays replaced and mutated in place between points) always
    equals ``len(json.dumps(payload without its text, default=str))`` and never raises."""
    sizer = vb.PayloadSizer(WireCosts(0, 0, 0, 1.0, 0, True, 0))
    for i, payload in enumerate(payloads):
        payload["page_content"] = "t"
        got = sizer.measure(VectorPoint(id=str(i), payload=payload)).payload_bytes
        assert got == _sized_json(payload)
        for at, key, text in mutate:
            target = payloads[at % len(payloads)].get(key)
            if isinstance(target, list):
                target.append(text)  # in place, after it was sized
        again = payloads[i]
        assert sizer.measure(VectorPoint(id=str(i), payload=again)).payload_bytes == _sized_json(again)


def _cache_utf8(text: str) -> None:
    """Make CPython cache the UTF-8 copy on ``text``, as a C API that reads it as UTF-8 does."""
    import ctypes

    size = ctypes.c_ssize_t()
    fn = ctypes.pythonapi.PyUnicode_AsUTF8AndSize
    fn.restype = ctypes.c_void_p
    fn.argtypes = [ctypes.py_object, ctypes.POINTER(ctypes.c_ssize_t)]
    assert fn(text, ctypes.byref(size))


def _fresh_cjk_batch(rng: random.Random, n: int = 20, chars: int = 3000) -> list[VectorPoint]:
    points = wp.make_points(rng, n, 128, shape="block", text_kind="cjk", membership="small")
    unit = wp.TEXTS["cjk"]
    for p in points:  # a fresh str per point, so no copy is cached yet
        p.payload["page_content"] = "".join([unit[(i + rng.randrange(len(unit))) % len(unit)] for i in range(chars)])
    return points


@pytest.mark.parametrize("chars", [3000, 7000, 12000])
async def test_handover_holds_when_a_utf8_copy_is_cached_between_reserve_and_push(chars: int) -> None:
    """At 128-d the per-point slack hides a shortfall of ``len`` only below about 3,500 characters; the 7,000 and 12,000 cells
    fail a reserve margin of ``3 * len + 1`` where the 3,000 one does not."""
    rng = random.Random(secrets.randbits(32))
    points = _fresh_cjk_batch(rng, chars=chars)
    assert all(len(p.payload["page_content"]) == chars for p in points)
    texts = [p.payload["page_content"] for p in points]
    other = (vb.sparse_extra_bytes(p.sparse_vector for p in points) + vb.ids_extra_bytes(
        len(points), max(vb.membership_id_count(p.payload) for p in points)
    ))

    def reserve_with(per_text: Any) -> int:  # noqa: ANN401
        return vb.batch_bytes(len(points), 128, sum(per_text(t) for t in texts)) + other

    reserved = reserve_with(vb.text_reserve)
    control = reserve_with(vb.text_charge)
    for t in texts:  # the copy is cached after the reservation, before the points are built and pushed
        _cache_utf8(t)
    charge = sum(vb.point_charge(p) for p in points)
    r = await ByteBudget(1 << 30).reserve(reserved)
    assert charge <= reserved
    r.resize_down(charge)  # does not raise
    r.release()
    # control: with ``text_charge`` on the reserve side the hand-over is a growth
    assert charge > control
    r2 = await ByteBudget(1 << 30).reserve(control)
    with pytest.raises(ValueError, match="can only shrink"):
        r2.resize_down(charge)
    r2.release()


def test_undersized_uses_text_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real = vb.text_reserve
    monkeypatch.setattr(vb, "text_reserve", lambda t: (seen.append(t), real(t))[1])
    rng = random.Random(secrets.randbits(32))
    vb.undersized(1 << 30, _stores()["opensearch"], 128, wp.make_points(rng, 3, 128, shape="block", text_kind="cjk"))
    assert len(seen) == 3


@pytest.mark.parametrize("chars", [3000, 12000])
@pytest.mark.parametrize("kind", ["ascii", "latin1", "accented-euro", "cjk", "emoji", "mixed"])
def test_point_charge_calibration_floor_for_text_kinds_and_sizes(kind: str, chars: int) -> None:
    """``point_charge >= measured`` (a floor of 1.0) with a UTF-8 copy cached on the text, for Latin-1, accented with ``\u20ac``,
    pure CJK, pure astral (emoji) and mixed text at 3,000 and 12,000 characters."""
    import tracemalloc

    units = {
        "ascii": "Quarterly maintenance of pump P-204 found bearing wear. ",
        "latin1": "Résumé détaillé: mise à jour livrée à Zürich, coût élevé. ",
        "accented-euro": "Coût total 12 \u20ac, remise à l'équipe. ",
        "cjk": "设备检修记录显示轴承磨损超过限值需要更换并重新校准",
        "emoji": "\U0001f6a8\U0001f527\U0001f44d\U0001f600",
        "mixed": "pump P-204 \u00e9t\u00e9 \u8bbe\u5907 \U0001f527 ok ",
    }
    rng = random.Random(secrets.randbits(32))
    wp.make_points(rng, 2, 128, shape="block")  # warm
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    points = wp.make_points(rng, 30, 128, shape="empty", membership="small")
    for p in points:
        unit = units[kind]
        p.payload["page_content"] = "".join(unit[i % len(unit)] for i in range(chars))
        _cache_utf8(p.payload["page_content"])
    measured = (tracemalloc.get_traced_memory()[0] - before) / len(points)
    tracemalloc.stop()
    charge = sum(vb.point_charge(p) for p in points) / len(points)
    assert charge >= measured, f"{kind} {chars}: charged {charge:.0f}, holds {measured:.0f} ({charge / measured:.2f})"


def test_text_charge_bounds_str_memory_and_text_reserve_covers_a_cached_copy() -> None:
    import sys

    assert vb._NON_ASCII_HEADER == sys.getsizeof(chr(0x100)) - 4
    rng = random.Random(secrets.randbits(32))
    pools = ("abc", "àéü€", "设备检修", "\U0001f527\U0001f600", "a设\U0001f527é")
    for _ in range(300):
        pool = rng.choice(pools)
        t = "".join(rng.choice(pool) for _ in range(rng.randint(1, 400)))
        before = vb.text_charge(t)
        assert before >= sys.getsizeof(t) + (0 if t.isascii() else len(t.encode()) + 1)
        _cache_utf8(t)
        assert vb.text_reserve(t) >= vb.text_charge(t) and vb.text_charge(t) >= sys.getsizeof(t) + (0 if t.isascii() else len(t.encode()) + 1)
        assert vb.text_reserve(t) >= before


def test_text_reserve_margin_is_four_per_character() -> None:
    t = "".join([wp.TEXTS["cjk"][i % 10] for i in range(7000)])
    assert vb.text_reserve(t) - vb.text_charge(t) == 4 * 7000 + 1


def test_the_prepared_upsert_docstring_does_not_claim_a_silenced_warning() -> None:
    doc = inspect.getdoc(QdrantService._upsert_prepared) or ""
    assert "silenced" not in doc and "warnings.catch_warnings" not in inspect.getsource(QdrantService._upsert_prepared)
