"""Regression tests for the review of the shared rate bucket: each one fails on the code before its fix.

Admitter: a store reply is applied to the waiter it was fetched for, not to the head of the line; settle and debit from
another loop or thread run on the home loop; a write answered BUSY is sent again; the admission deadline covers parks and the
start wait; the returned ticket is due now; the repack limit is a size the rule admits. Reference and Lua: a valid reservation
survives a read.
"""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING

import fakeredis
import pytest

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited
from tests.support.rate_bucket_clock import clocked_script, normalise
from tests.support.rate_bucket_fakes import (
    START_US,
    FakeStore,
    make_bucket,
    run_virtual,
)

if TYPE_CHECKING:
    from collections.abc import Callable

LIMITS = rb.RateLimits(tpm=200_000)
OK_AT_5S = rb.Reply(ops.OK, (5_000_000, 0, 0), False, 0, "", "")


async def _until(done: Callable[[], bool], *, within: float = 60.0) -> None:
    """Wait (on the loop's clock) until ``done()``; fail if it does not become true."""
    loop = asyncio.get_running_loop()
    end = loop.time() + within
    while not done():
        assert loop.time() < end, "the condition never became true"
        await asyncio.sleep(0.0005)


def test_a_reply_is_applied_to_its_own_waiter_when_an_earlier_one_rejoined() -> None:
    """B's ADMIT is in flight when A (an earlier arrival, back from a park) rejoins in front of it. B's ticket goes to B and A
    stays in the line for its own ADMIT: two admissions, two ADMIT calls, nobody left waiting."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        adm = b.admitter
        loop = asyncio.get_running_loop()
        late = asyncio.create_task(b.admit(rb.Cost(1, 100)))
        await _until(lambda: adm._inflight is not None)
        early = rb._Waiter(rb.Cost(1, 100), rb.AdmitAllowance(), -1, loop, loop.time())
        early.fut = loop.create_future()
        adm._enqueue(early)
        await asyncio.wait([late, early.fut], timeout=30)
        assert late.done() and early.fut.done(), "a waiter was left waiting"
        assert isinstance(early.fut.result(), rb.Ticket)
        assert store.calls_by_op["ADMIT"] == 2, store.calls_by_op

    run_virtual(main)


def test_settle_from_another_thread_arms_the_batch_on_the_home_loop() -> None:
    """a caller on another loop settles; the PostgreSQL batch timer is armed from the home loop's own thread."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, batch_writes=True)
        loop = asyncio.get_running_loop()
        home_thread, armed_on = threading.get_ident(), []
        real = loop.call_later

        def call_later(delay, cb, *a):  # noqa: ANN202
            armed_on.append(threading.get_ident())
            return real(delay, cb, *a)

        loop.call_later = call_later  # type: ignore[method-assign]

        def other_loop() -> None:
            async def work() -> None:
                b.writes.settle(0.0, 50.0, ok=True, epoch=0)
                b.writes.debit("query", rb.Cost(1, 10))

            asyncio.run(work())

        await asyncio.to_thread(other_loop)
        await _until(lambda: store.calls_by_op.get("SETTLE") == 1 and store.calls_by_op.get("DEBIT") == 1)
        assert armed_on and set(armed_on) == {home_thread}, armed_on
        assert store.calls_by_op.get("SETTLE") == 1 and store.calls_by_op.get("DEBIT") == 1, store.calls_by_op

    run_virtual(main)


def test_a_write_answered_busy_is_sent_again_and_then_counted_when_dropped() -> None:
    """BUSY to a write is a lock timeout (nothing applied): it is sent again, at most four times, then counted."""
    busy = rb.Reply(ops.BUSY, (200_000,), False, 0, "", "")

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        store.responses = [busy, busy]
        b.writes.settle(0.0, 50.0, ok=True, epoch=0)
        await _until(lambda: store.calls_by_op.get("SETTLE", 0) == 3)
        assert store.calls_by_op["SETTLE"] == 3, store.calls_by_op  # two BUSY, then applied
        before = rb.METRICS["embed_rate_write_dropped_total"]
        store.responses = [busy] * 4
        b.writes.settle(0.0, 50.0, ok=True, epoch=0)
        await _until(lambda: store.calls_by_op.get("SETTLE", 0) == 7 and not b.writes._tasks)
        assert store.calls_by_op["SETTLE"] == 7 and rb.METRICS["embed_rate_write_dropped_total"] == before + 1

    run_virtual(main)


def test_a_pause_does_not_carry_a_waiter_past_the_admission_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rb, "MAX_ADMIT_WAIT_S", 5.0)

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        store.responses = [rb.Reply(ops.PAUSED, (30_000_000, 0), False, 0, "", "")]
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(EmbeddingRateLimited):
            await b.admit(rb.Cost(1, 100), allowance=rb.AdmitAllowance(limit_s=120))
        # wall-clock-ok: loop.time() is the virtual-time loop's own clock, not the host's
        assert loop.time() - t0 <= 5.5, loop.time() - t0

    run_virtual(main)


def test_a_start_wait_past_the_deadline_is_refunded_and_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rb, "MAX_ADMIT_WAIT_S", 1.0)

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        store.responses = [OK_AT_5S]
        with pytest.raises(EmbeddingRateLimited):
            await b.admit(rb.Cost(1, 100))
        await _until(lambda: store.calls_by_op.get("SETTLE") == 1 and not b.writes._tasks)
        assert store.calls_by_op.get("SETTLE") == 1, "the committed charge was not given back"

    run_virtual(main)


def test_the_returned_ticket_is_due_now() -> None:
    """admit sleeps the start wait itself and hands back wait_s 0, so a caller that sleeps wait_s does not wait twice."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        store.responses = [OK_AT_5S]
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        ticket = await b.admit(rb.Cost(1, 100))
        # wall-clock-ok: loop.time() is the virtual-time loop's own clock, not the host's
        assert 5 <= loop.time() - t0 < 5.5 and ticket.wait_s == 0

    run_virtual(main)


def test_the_repack_limit_is_the_largest_size_the_rule_admits() -> None:
    """tpm 1,000 at an 85% target admits 850 tokens: the limit RepackNeeded names is 850 and a chunk of that size is admitted."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", rb.RateLimits(tpm=1000))
        with pytest.raises(rb.RepackNeeded) as exc:
            await b.admit(rb.Cost(1, 1000))
        assert exc.value.limit == 850
        assert (await b.admit(rb.Cost(1, exc.value.limit))).epoch >= 0

    run_virtual(main)


def _admit_args(**kw: object) -> dict[str, str]:
    return ops.args_of("ADMIT", tpm=60, target=1_000_000, member="m", **kw)


def test_a_valid_reservation_survives_a_read_in_the_reference() -> None:
    """two 1-token sends leave 2 s of backlog; one 60-token send then reserves to +62 s; a read at +10 ms keeps that TAT."""
    now = float(START_US)
    st = ops.BucketState()
    for cost in (1, 1, 60):
        st, _ = ops.step(st, _admit_args(cost_t=cost), None, now)
    before = float(st.fields["tt"])
    st, _ = ops.step(st, ops.args_of("MEMBERS", tpm=60, target=1_000_000, member="m"), None, now + 10_000)
    assert float(st.fields["tt"]) == before == now + 62_000_000


async def test_a_valid_reservation_survives_a_read_in_the_lua_script() -> None:
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    for cost in (1, 1, 60):
        await _lua(redis, _admit_args(cost_t=cost), START_US)
    await _lua(redis, ops.args_of("MEMBERS", tpm=60, target=1_000_000, member="m"), START_US + 10_000)
    assert float(await redis.hget("{emb:rv}:s", "tt")) == START_US + 62_000_000


async def _lua(redis: fakeredis.FakeAsyncRedis, args: dict[str, str], now: float) -> list[object]:
    argv = [args[n] for n in ops.ARG_NAMES]
    return normalise(await redis.eval(clocked_script(), 2, "{emb:rv}:s", "{emb:rv}:m", *argv, str(int(now))))


@pytest.mark.timeout(10)
def test_drain_returns_when_a_write_has_just_finished() -> None:
    """a write that completed but whose task is still in the set (its callback not yet run) must not make drain spin."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        finished = asyncio.create_task(asyncio.sleep(0))
        await finished
        b.writes._tasks.add(finished)  # finished, and its removal callback never runs: a drain that waits on it never returns
        await b.drain()

    run_virtual(main)
