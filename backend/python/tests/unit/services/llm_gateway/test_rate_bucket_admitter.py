"""The per-process admitter: one FIFO per key, one store call in flight, waits and hand-backs, on a virtual-time loop."""

from __future__ import annotations

import asyncio
import logging

import pytest

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited
from tests.support.rate_bucket_fakes import FakeStore, make_bucket, run_virtual

LIMITS = rb.RateLimits(tpm=200_000)


async def _fleet(*, procs: int, records: int, seconds: float, batch_writes: bool = False, poll_without_fifo: bool = False,
                 sleeps: list[float] | None = None) -> tuple[FakeStore, int]:  # fmt: skip
    """`procs` processes x `records` records admitting 1,000-token batches for `seconds`; returns the store and the number
    of admissions."""
    store, done = FakeStore(), [0]
    buckets = [make_bucket(store, f"p{i}", LIMITS, batch_writes=batch_writes, sleeps=sleeps) for i in range(procs)]
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds

    async def poll(bucket: rb.RateBucket, cost: rb.Cost) -> rb.Ticket:
        """Every waiter asks the store itself (no shared line)."""
        while True:
            reply = await bucket.engine.call(
                bucket.key, rb._args("ADMIT", LIMITS, member=bucket.member, cost_r=cost.requests, cost_t=cost.tokens)
            )
            if reply.code == ops.OK:
                return rb.Ticket(bucket.key, reply.head[1], cost, reply.head[0] / 1e6)
            await asyncio.sleep(max(0.05, min(reply.head[0] / 1e6, 2.0)))

    async def record(bucket: rb.RateBucket) -> None:
        cost = rb.Cost(1, 1000)
        while loop.time() < end:
            ticket = await (poll(bucket, cost) if poll_without_fifo else bucket.admit(cost))
            await asyncio.sleep(ticket.wait_s)
            done[0] += 1
            await bucket.settle(ticket, cost, ok=True)
            await asyncio.sleep(0.02)

    tasks = [asyncio.create_task(record(b)) for b in buckets for _ in range(records)]
    await asyncio.wait(tasks, timeout=seconds + 400)
    for t in tasks:
        t.cancel()
    for b in buckets:
        await b.drain()
    return store, done[0]


def test_fifo_one_outstanding() -> None:
    """4 processes x 16 records: at most 6 ADMIT calls per admission, one ADMIT in flight per process, BUSY sleeps of at
    least 50 ms."""
    sleeps: list[float] = []

    async def main() -> None:
        store, admitted = await _fleet(procs=4, records=16, seconds=300, sleeps=sleeps)
        calls = store.calls_by_op["ADMIT"]
        assert admitted > 500
        assert calls / admitted <= 6, calls / admitted
        assert max(v for v in store.max_in_flight.values()) == 1
        assert min(sleeps) >= 0.05

    run_virtual(main)


def test_negative_no_fifo() -> None:
    """every waiter polls ADMIT itself: more than 50 calls per admission."""

    async def main() -> None:
        store, admitted = await _fleet(procs=4, records=16, seconds=300, poll_without_fifo=True)
        assert store.calls_by_op["ADMIT"] / admitted > 50

    run_virtual(main)


def test_pg_busy_sleeps_follow_the_streak() -> None:
    """a BUSY sleeps max(200 ms x 2^min(k-1, 3), retry) x U(1, 1.5), with no 2 s cap."""
    sleeps: list[float] = []

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, batch_writes=True, sleeps=sleeps)
        busy = rb.Reply(ops.BUSY, (100_000,), False, 0, "", "")
        store.responses = [busy] * 5 + [rb.Reply(ops.BUSY, (9_000_000,), False, 0, "", "")]
        ticket = await b.admit(rb.Cost(1, 100))
        assert ticket.epoch == 0
        ks = [0.2, 0.4, 0.8, 1.6, 1.6]
        for got, base in zip(sleeps[:5], ks, strict=True):
            assert base <= got <= base * 1.5 + 1e-9, (got, base)
        assert 9.0 <= sleeps[5] <= 13.5, "no 2 s cap on pg_state"

    run_virtual(main)


def test_limit_cleared_mid_wait() -> None:
    """a limit cleared while 10 waiters are queued releases all of them within one admitter iteration; they send with
    no ticket and make no further store call."""

    async def main() -> None:
        store, reg = FakeStore(), rb.LimitsRegistry()
        b = make_bucket(store, "p0", rb.RateLimits(tpm=1000), registry=reg)
        for _ in range(3):  # fill the backlog so the waiters stay queued
            store.state, _r = ops.step(store.state, ops.args_of("DEBIT", tpm=1000, cost_t=900, member="x"), None, store.now_us())
        tasks = [asyncio.create_task(b.admit(rb.Cost(1, 500))) for _ in range(10)]
        await asyncio.sleep(1)
        assert not any(t.done() for t in tasks)
        calls = sum(store.calls_by_op.values())
        reg.set(b.key, None)
        done, pending = await asyncio.wait(tasks, timeout=5)
        assert not pending
        assert all(t.result().epoch == -1 for t in done)
        assert sum(store.calls_by_op.values()) <= calls + 1
        reg.set(b.key, rb.RateLimits(tpm=200_000))
        lowered = await b.admit(rb.Cost(1, 100))
        assert lowered.epoch >= 0

    run_virtual(main)


def test_mismatch_head_is_parked_and_next_served() -> None:
    """a BUSY_MISMATCH head leaves the line for 5 s (releasing its reservation) and the next waiter is served
    at once; the parked one rejoins with its arrival number."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        events: list[str] = []

        async def release() -> None:
            events.append("release")

        async def reacquire() -> None:
            events.append("reacquire")

        store.responses = [rb.Reply(ops.BUSY_MISMATCH, (5_000_000,), True, 0, "a", "b")]
        first = asyncio.create_task(b.admit(rb.Cost(1, 100), allowance=rb.AdmitAllowance(release=release, reacquire=reacquire)))
        await asyncio.sleep(0.001)
        second = asyncio.create_task(b.admit(rb.Cost(1, 100)))
        t0 = asyncio.get_running_loop().time()
        await second
        assert not first.done(), "the next waiter was served while the parked one was still away"
        assert events == ["release"]
        await first
        assert events == ["release", "reacquire"]
        assert asyncio.get_running_loop().time() - t0 >= 5.0

    run_virtual(main)


def test_arrival_order_among_present_waiters() -> None:
    """waiters are admitted in arrival order."""

    async def main() -> None:
        store, order = FakeStore(), []
        b = make_bucket(store, "p0", rb.RateLimits(tpm=60_000))

        async def one(i: int) -> None:
            ticket = await b.admit(rb.Cost(1, 700))
            await asyncio.sleep(ticket.wait_s)
            order.append(i)

        tasks = []
        for i in range(12):
            tasks.append(asyncio.create_task(one(i)))
            await asyncio.sleep(0.001)
        await asyncio.wait(tasks, timeout=300)
        assert order == list(range(12))

    run_virtual(main)


def test_pause_hands_back_waiters_without_allowance_and_parks_the_rest() -> None:
    """PAUSED: a waiter whose allowance is shorter than the pause leaves with EmbeddingRateLimited(retry_after=remaining); the
    others release, wait for the resume, and are admitted after it."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        log: list[str] = []

        async def release() -> None:
            log.append("release")

        async def reacquire() -> None:
            log.append("reacquire")

        store.responses = [rb.Reply(ops.PAUSED, (20_000_000, 3), False, 0, "", "")]
        short = asyncio.create_task(b.admit(rb.Cost(1, 100), allowance=rb.AdmitAllowance(limit_s=5)))
        long = asyncio.create_task(b.admit(rb.Cost(1, 100), allowance=rb.AdmitAllowance(release=release, reacquire=reacquire)))
        with pytest.raises(EmbeddingRateLimited) as exc:
            await short
        assert 19 <= exc.value.retry_after <= 20.5
        t0 = asyncio.get_running_loop().time()
        ticket = await long
        assert log == ["release", "reacquire"] and ticket.epoch == 0
        assert asyncio.get_running_loop().time() - t0 >= 19

    run_virtual(main)


def test_too_large_outcomes() -> None:
    """TOO_LARGE: several texts raise RepackNeeded(lo); one text raises EmbeddingRequestTooLarge when terminal, otherwise
    EmbeddingRateLimited(60)."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        too_large = lambda terminal, capped=0: rb.Reply(ops.TOO_LARGE, (2, 200_000, terminal, capped), False, 0, "", "")  # noqa: E731
        store.responses = [too_large(0)]
        with pytest.raises(rb.RepackNeeded) as exc:
            await b.admit(rb.Cost(1, 10_000_000))
        assert exc.value.limit == 170_000 and exc.value.dimension == "tokens"  # 85% of the 200,000 limit
        single = rb.AdmitAllowance(single=True)
        store.responses = [too_large(1)]
        with pytest.raises(rb.EmbeddingRequestTooLarge):
            await b.admit(rb.Cost(1, 10_000_000), allowance=single)
        store.responses = [too_large(0, 1)]
        before = rb.METRICS["embed_rate_terminal_refusals_capped_total"]
        with pytest.raises(EmbeddingRateLimited) as exc2:
            await b.admit(rb.Cost(1, 10_000_000), allowance=rb.AdmitAllowance(single=True))
        assert exc2.value.retry_after == 60 and rb.METRICS["embed_rate_terminal_refusals_capped_total"] == before + 1

    run_virtual(main)


def test_store_down_waiters_leave_after_the_store_wait() -> None:
    """nothing is sent while the store is down; at 59 s nobody has left; after 60 s each waiter has
    released its reservation and raises RateBucketUnavailable (sent=False, not rate_limited); when the store answers again
    the others resume in arrival order."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        store.down = True
        log: list[str] = []

        def allowance(name: str) -> rb.AdmitAllowance:
            async def release() -> None:
                log.append("release " + name)

            async def reacquire() -> None:
                log.append("reacquire " + name)

            return rb.AdmitAllowance(release=release, reacquire=reacquire)

        t = [asyncio.create_task(b.admit(rb.Cost(1, 100), allowance=allowance(n))) for n in "abc"]
        await asyncio.sleep(59)
        assert not any(x.done() for x in t)
        assert store.calls_by_op.get("ADMIT", 0) >= 1
        await asyncio.sleep(2)
        assert all(x.done() for x in t)
        for x in t:
            exc = x.exception()
            assert isinstance(exc, rb.RateBucketUnavailable) and exc.sent is False
            assert not getattr(exc, "rate_limited", False) and exc.retry_after == 30
        assert sorted(entry for entry in log if entry.startswith("release")) == ["release a", "release b", "release c"]

        # the store comes back while others wait: they resume in arrival order and re-reserve
        order: list[str] = []
        t2 = []
        for n in "xyz":
            async def go(n: str = n) -> None:
                ticket = await b.admit(rb.Cost(1, 100), allowance=allowance(n))
                await asyncio.sleep(ticket.wait_s)
                order.append(n)

            t2.append(asyncio.create_task(go()))
            await asyncio.sleep(0.001)
        await asyncio.sleep(20)
        store.down = False
        await asyncio.wait(t2, timeout=60)
        assert order == ["x", "y", "z"]

    run_virtual(main)


def test_cancelled_head_is_refunded() -> None:
    """A cancelled waiter whose ADMIT committed is refunded (SETTLE of minus what was charged): the TAT returns."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        t = asyncio.create_task(b.admit(rb.Cost(1, 5000)))
        for _ in range(3):
            await asyncio.sleep(0)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        await asyncio.sleep(1)
        await b.drain()
        tt = float(store.state.fields.get("tt", "0"))
        assert tt <= store.now_us() + 1, "the committed cost came back"

    run_virtual(main)


def test_settle_refunds_only_what_was_not_sent() -> None:
    """nothing sent refunds the whole charge; on success the delta is actual - charged; on failure the
    delta is never negative (a send of a fan-out may still be in flight)."""

    async def main() -> None:
        unit = 60e6 / (200_000 * 0.85)

        async def tat_ahead_after(actual, ok) -> float:
            store = FakeStore()
            b = make_bucket(store, "p0", LIMITS)
            t = await b.admit(rb.Cost(3, 3000))
            await b.settle(t, actual, ok=ok)
            await b.drain()
            return float(store.state.fields["tt"]) - store.now_us()

        assert await tat_ahead_after(None, False) == pytest.approx(0, abs=5000)
        assert await tat_ahead_after(rb.Cost(1, 1000), True) == pytest.approx(1000 * unit, abs=5000)
        assert await tat_ahead_after(rb.Cost(1, 1000), False) == pytest.approx(3000 * unit, abs=5000)
        assert await tat_ahead_after(rb.Cost(5, 4000), False) == pytest.approx(4000 * unit, abs=5000)

    run_virtual(main)


def test_batched_writes_are_summed() -> None:
    """On pg_state SETTLE and DEBIT are summed per key and written every 200 ms: 50 debits are one store call."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, batch_writes=True)
        for _ in range(50):
            await b.debit(rb.Cost(1, 100), kind="index")
        assert store.calls_by_op.get("DEBIT", 0) == 0
        await asyncio.sleep(0.5)
        assert store.calls_by_op["DEBIT"] == 1
        b.debit_threadsafe(rb.Cost(1, 100), kind="query")
        await asyncio.sleep(0.5)
        assert store.calls_by_op["DEBIT"] == 2

    run_virtual(main)


def test_throttle_uses_the_ticket_epoch() -> None:
    """A 429 with a ticket escalates once per epoch; with no ticket it sends epoch -1 and never raises, even when the store
    is down."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        t = await b.admit(rb.Cost(1, 100))
        for _ in range(5):
            await b.throttled(t, None)
        assert store.state.fields["pn"] == "1"
        store.down = True
        await b.throttled(None, 3.0)

    run_virtual(main)


def test_registry_refresh_is_rate_limited() -> None:
    """request_refresh starts the refresher at most once per 5 s per key."""

    async def main() -> None:
        now, calls = [0.0], []
        reg = rb.LimitsRegistry(clock=lambda: now[0])
        key = rb.BucketKey("k")

        async def refresh() -> None:
            calls.append(1)

        reg.register_refresher(key, refresh)
        assert reg.request_refresh(key) and not reg.request_refresh(key)
        now[0] = 4.9
        assert not reg.request_refresh(key)
        now[0] = 5.1
        assert reg.request_refresh(key)
        await asyncio.sleep(0)
        assert len(calls) == 2
        assert not reg.request_refresh(rb.BucketKey("none"))

    run_virtual(main)


def test_rate_limits_validation() -> None:
    for bad in (0, -1, 10**9 + 1, 1.5, True):
        with pytest.raises(ValueError):
            rb.RateLimits(rpm=bad)  # type: ignore[arg-type]
    assert rb.RateLimits().is_empty and not rb.RateLimits(tpm=1).is_empty


def test_a_long_mismatch_names_the_stale_caller() -> None:
    """a reply that says callers have disagreed for over 30 s asks for a refresh of the key's limits
    and counts the stale caller by its member id."""

    async def main() -> None:
        store, reg = FakeStore(), rb.LimitsRegistry()
        b = make_bucket(store, "p0", LIMITS, registry=reg)
        asked = []

        async def refresh() -> None:
            asked.append(1)

        reg.register_refresher(b.key, refresh)
        store.responses = [rb.Reply(ops.OK, (0, 0), True, 31_000_000, "pod-new", "pod-stale")]
        await b.admit(rb.Cost(1, 100))
        await asyncio.sleep(0)
        assert asked and rb.METRICS["embed_rate_limits_stale_caller_total:pod-new"] >= 1

    run_virtual(main)


def test_redis_busy_sleep_has_a_50_ms_floor_and_a_2_s_cap() -> None:
    """a BUSY on the Redis engine sleeps max(50 ms, min(retry, 2 s)) x U(1, 1.2): a tiny hint cannot make a hot loop."""
    sleeps: list[float] = []

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, sleeps=sleeps)
        store.responses = [rb.Reply(ops.BUSY, (1_000,), False, 0, "", ""), rb.Reply(ops.BUSY, (9_000_000,), False, 0, "", "")]
        await b.admit(rb.Cost(1, 100))
        assert 0.05 <= sleeps[0] <= 0.06 + 1e-9, sleeps
        assert 2.0 <= sleeps[1] <= 2.4 + 1e-9, sleeps

    run_virtual(main)


def test_a_parked_waiter_rejoins_by_arrival_number() -> None:
    """A is parked for a mismatch while B and C wait; when A rejoins at 5 s it is served before B and C (it arrived first),
    not behind them."""

    async def main() -> None:
        store, order = FakeStore(), []
        b = make_bucket(store, "p0", LIMITS)

        async def release() -> None:
            return None

        async def reacquire() -> None:
            return None

        busy = rb.Reply(ops.BUSY, (2_000_000,), False, 0, "", "")
        store.responses = [rb.Reply(ops.BUSY_MISMATCH, (5_000_000,), True, 0, "a", "b"), busy, busy, busy]

        async def one(name: str, **kw) -> None:
            await b.admit(rb.Cost(1, 100), **kw)
            order.append(name)

        tasks = [asyncio.create_task(one("A", allowance=rb.AdmitAllowance(release=release, reacquire=reacquire)))]
        await asyncio.sleep(0.001)
        tasks += [asyncio.create_task(one("B")), asyncio.create_task(one("C"))]
        await asyncio.wait(tasks, timeout=60)
        assert order == ["A", "B", "C"], order

    run_virtual(main)


def test_a_caller_that_arrived_during_a_pause_passes_the_parked_one_by_one_admission_at_most() -> None:
    """A parks on a pause and B, then C, arrive while it lasts. When the pause ends B's ADMIT is already in flight when A
    rejoins, so B is admitted first; A is next, ahead of C, which arrived later. The inversion is one admission, not a queue."""

    async def main() -> None:
        store, order = FakeStore(), []
        b = make_bucket(store, "p0", LIMITS)

        async def release() -> None:
            return None

        store.responses = [rb.Reply(ops.PAUSED, (5_000_000, 0), False, 0, "", "")]

        async def one(name: str, **kw) -> None:
            await b.admit(rb.Cost(1, 100), **kw)
            order.append(name)

        tasks = [asyncio.create_task(one("A", allowance=rb.AdmitAllowance(release=release, reacquire=release)))]
        await asyncio.sleep(1.0)
        tasks.append(asyncio.create_task(one("B")))
        await asyncio.sleep(0.001)
        tasks.append(asyncio.create_task(one("C")))
        await asyncio.wait(tasks, timeout=60)
        assert order == ["B", "A", "C"], order

    run_virtual(main)


def test_a_failing_refresh_is_consumed_and_counted(caplog: pytest.LogCaptureFixture) -> None:
    """a limits refresher that raises keeps the last limits, leaves no unretrieved task exception behind, and logs one
    warning that names the event and the exception class only (not the message, which can carry provider text)."""

    async def main() -> None:
        reg = rb.LimitsRegistry()
        key = rb.BucketKey("refresh")

        async def boom() -> None:
            raise RuntimeError("provider said no")

        reg.register_refresher(key, boom)
        before = rb.METRICS["embed_rate_refresh_failed"]
        assert reg.request_refresh(key)
        await asyncio.sleep(0.01)
        assert rb.METRICS["embed_rate_refresh_failed"] == before + 1
        assert not rb._BACKGROUND

    with caplog.at_level(logging.WARNING, logger=rb.logger.name):
        run_virtual(main)
    records = [r for r in caplog.records if r.getMessage() == "embed_rate.refresh_failed"]
    assert len(records) == 1 and records[0].levelno == logging.WARNING
    assert records[0].error_class == "RuntimeError"  # type: ignore[attr-defined]
    assert "provider said no" not in caplog.text
    plain = set(vars(logging.LogRecord("n", logging.WARNING, "p", 1, "m", None, None)))
    extras = {k: v for k, v in vars(records[0]).items() if k not in plain | {"message", "asctime", "taskName", "request_id", "task", "trace"}}
    assert extras == {"error_class": "RuntimeError"}, "the structured fields carry the class and nothing else"
    assert "provider said no" not in str(vars(records[0]))
