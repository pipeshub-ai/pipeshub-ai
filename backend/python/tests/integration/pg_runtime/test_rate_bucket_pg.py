"""The shared rate bucket on a real PostgreSQL (``REDIS_MODE=postgres``): the engine runs the reference rules in an advisory
-locked transaction on the database clock.

CI runs these on the migrated database of ``pg-runtime.yml`` (``PG_RUNTIME_TEST_URL``). On a developer machine without the
migration tooling, ``RATE_BUCKET_PG_RAW_URL`` (a throwaway server) runs the same tests over ``tests/support/raw_pg_state.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid

import pytest

from app.core.db.errors import LockTimeout
from app.services import pg_state
from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.pg_runtime import RuntimeDb
from app.services.pg_state import PgState
from tests.support.require_service import missing

LIMITS_RPM = rb.RateLimits(rpm=600)


@pytest.fixture
async def make_state(monkeypatch):  # noqa: ANN201
    """A factory of ``PgState`` objects, one per simulated process (each with its own connections)."""
    raw = os.environ.get("RATE_BUCKET_PG_RAW_URL")
    url = os.environ.get("PG_RUNTIME_TEST_URL")
    opened: list = []
    if url:
        monkeypatch.setenv("PG_CORE_URL", url)
        monkeypatch.setenv("PG_POOLER", "none")
        monkeypatch.setenv("PG_RUNTIME_SERVICE", os.environ.get("PG_RUNTIME_TEST_SERVICE", "connectors"))
        monkeypatch.delenv("PG_LISTEN_URL", raising=False)

        async def factory() -> PgState:
            return PgState(RuntimeDb())

    elif raw:
        from tests.support.raw_pg_state import RawRuntime

        async def factory() -> PgState:
            rt = await RawRuntime.open(raw)
            opened.append(rt)
            return PgState(rt)  # type: ignore[arg-type]

    else:
        missing("PG_RUNTIME_TEST_URL is not set")
    yield factory
    for rt in opened:
        await rt.close()


@pytest.fixture
def key() -> rb.BucketKey:
    return rb.BucketKey("it" + uuid.uuid4().hex[:12])


async def _hold_lock(state: PgState, key: rb.BucketKey, seconds: float, held: asyncio.Event) -> None:
    async with state.locked("emb:" + key.pk):
        held.set()
        await asyncio.sleep(seconds)


async def test_lock_timeout_reads_as_busy_within_a_second(make_state, key) -> None:
    """another session holds the key's advisory lock for 2 s: the engine gets LockTimeout within 1 s (800 ms)
    and reads it as BUSY, not as a store error and not after the unit's own default timeout."""
    holder, engine = await make_state(), rb.PgEngine(await make_state())
    held = asyncio.Event()
    task = asyncio.create_task(_hold_lock(holder, key, 2.0, held))
    await held.wait()
    t0 = time.monotonic()
    reply = await engine.call(key, rb._args("ADMIT", LIMITS_RPM, member="p0", cost_r=1))
    took = time.monotonic() - t0
    assert reply.code == ops.BUSY and 0.6 <= took <= 1.0, took
    await task
    assert (await engine.call(key, rb._args("ADMIT", LIMITS_RPM, member="p0", cost_r=1))).code == ops.OK


async def test_negative_lock_order(make_state, key) -> None:
    """``lock_timeout`` set after the advisory lock does not bound the wait for it: the call is still blocked at 1 s
    and no LockTimeout is raised (the gate of the test above fails)."""
    holder, state = await make_state(), await make_state()
    held = asyncio.Event()
    task = asyncio.create_task(_hold_lock(holder, key, 2.0, held))
    await held.wait()

    async def wrong_order() -> None:
        async with await state._tx() as tx:
            await tx.fetchval(pg_state._POOL_LOCK, "emb:" + key.pk)
            await tx.fetchval(pg_state._LOCK_TIMEOUT, "800")

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(wrong_order(), 1.0)
    await task
    with pytest.raises(LockTimeout):  # and the real order does raise it, on the same blocker
        held.clear()
        task = asyncio.create_task(_hold_lock(holder, key, 2.0, held))
        await held.wait()
        async with state.locked("emb:" + key.pk, lock_timeout_ms=800):
            pass
    await task


async def test_two_processes_two_workers_share_one_bucket(make_state, key) -> None:
    """two processes x two workers share one bucket at 600 RPM (8.5/s): the cost sent in the run stays within
    r x (W + B) and reaches at least 85% of r x W (a shortened 20 s run)."""
    rate, seconds, sends = 600 * 0.85 / 60, 20.0, []
    buckets = [rb.RateBucket(key, rb.PgEngine(await make_state()), _registry(), member=f"pod{i}") for i in range(2)]
    t0 = time.monotonic()

    async def worker(bucket: rb.RateBucket) -> None:
        while time.monotonic() - t0 < seconds:
            ticket = await bucket.admit(rb.Cost(1, 0))
            await asyncio.sleep(ticket.wait_s)
            sends.append(time.monotonic() - t0)

    await asyncio.gather(*(worker(b) for b in buckets for _ in range(2)))
    for b in buckets:
        await b.drain()
    inside = [s for s in sends if s <= seconds]
    assert len(inside) <= rate * (seconds + 1.0) + 2, len(inside)
    assert len(inside) >= 0.85 * rate * seconds, len(inside)
    assert sum(b.engine.transactions for b in buckets) / (len(inside) or 1) <= 6, "at most 6 transactions per admission"


def _registry() -> rb.LimitsRegistry:
    reg = rb.LimitsRegistry()
    return _Fixed(reg)


class _Fixed:
    """A registry that gives every key the 600 RPM limit."""

    def __init__(self, reg: rb.LimitsRegistry) -> None:
        self._reg = reg

    def get(self, key: rb.BucketKey) -> rb.RateLimits:
        return LIMITS_RPM

    def __getattr__(self, name: str):  # noqa: ANN204
        return getattr(self._reg, name)


async def test_the_advisory_lock_serialises_concurrent_updates(make_state, key) -> None:
    """8 concurrent DEBITs lose no update. Each DEBIT, under the key's lock, reads the database clock and sets
    TAT = max(TAT, now) + unit, so the batch ends at max(TAT before, clock before) + 8 units, plus at most the batch's own
    duration if the clock overtook the TAT inside it. The setup's duration does not matter; a lost update is a unit short
    whenever the batch takes less than a unit (117 ms)."""
    engines = [rb.PgEngine(await make_state()) for _ in range(4)]
    unit = 60e6 / (600 * 0.85)
    args = rb._args("DEBIT", LIMITS_RPM, member="p", cost_r=1)
    await engines[0].call(key, args)
    state = await make_state()

    async def tat_and_clock() -> tuple[float, int]:
        async with state.locked("emb:" + key.pk) as tx:
            return float(json.loads(await tx.get(f"emb:{key.pk}:s"))["tr"]), await tx.now_us()

    before, start = await tat_and_clock()
    await asyncio.gather(*(engines[i % 4].call(key, args) for i in range(8)))
    after, end = await tat_and_clock()
    rounding = 8 * 0.5  # the TAT is stored as whole microseconds after each DEBIT
    excess = after - (max(before, start) + 8 * unit)
    assert -rounding <= excess <= end - start + rounding, (excess, end - start)


async def test_rows_expire_and_members_are_listed(make_state, key) -> None:
    """the state row lives 15 minutes and a member row 10 minutes (database clock); MEMBERS lists the members and LEAVE
    removes one."""
    engine = rb.PgEngine(await make_state())
    for member in ("a", "b:p2"):
        await engine.call(key, rb._args("ADMIT", LIMITS_RPM, member=member, cost_r=1))
    assert (await engine.call(key, rb._args("MEMBERS", LIMITS_RPM, member="a"))).head == (2, 2)
    await engine.call(key, rb._args("LEAVE", LIMITS_RPM, member="a"))
    assert (await engine.call(key, rb._args("MEMBERS", LIMITS_RPM, member="b:p2"))).head == (1, 1)
    state = await make_state()
    async with await state._tx(write=False) as tx:
        ttl = await tx.fetch(
            "SELECT key, extract(epoch FROM (expires_at - clock_timestamp())) AS s FROM platform.kv_entries WHERE key LIKE $1",
            f"state:emb:{key.pk}:%",
        )
    secs = {r["key"].rsplit(":", 1)[0] if r["key"].endswith(":s") else "m": r["s"] for r in ttl}
    assert 880 <= max(r["s"] for r in ttl if r["key"].endswith(":s")) <= 900
    assert all(540 <= r["s"] <= 600 for r in ttl if ":m:" in r["key"]), secs


async def test_stalled_holder_reads_as_busy_never_as_a_store_error(make_state, key) -> None:
    """one session keeps taking the key's lock for 0.95 s while 12 callers hammer ADMIT for 6 s: every call is OK or BUSY
    (a lock wait that ends just under the lock timeout, plus its statements, is not an outage). The engine's call budget is the
    call timeout plus the lock timeout, so a lock wait never takes the statements' time (pinned without a database in
    ``test_rate_bucket_pg_clock.py``); the engines here get a wide budget so a starved runner's slow statement is not read as
    the store error this test is about."""
    end = time.monotonic() + 6.0
    outcomes: list[str] = []
    # The call budget is not what this test judges (the lock wait is): it is wide so a starved runner cannot turn a slow
    # statement into a TimeoutError that reads as a store error.
    engines = [rb.PgEngine(await make_state(), timeout_s=10.0) for _ in range(12)]
    holder = await make_state()

    async def stall() -> None:
        while time.monotonic() < end:
            async with holder.locked("emb:" + key.pk):
                await asyncio.sleep(0.95)
            await asyncio.sleep(0.5)

    async def caller(i: int, engine: rb.PgEngine) -> None:
        while time.monotonic() < end:
            try:
                reply = await engine.call(key, rb._args("ADMIT", rb.RateLimits(rpm=100_000), member=f"p{i}", cost_r=1))
                outcomes.append("ok" if reply.code in (ops.OK, ops.BUSY) else f"code{reply.code}")
            except Exception as exc:
                outcomes.append(type(exc).__name__)

    await asyncio.gather(stall(), *(caller(i, e) for i, e in enumerate(engines)))
    assert outcomes and set(outcomes) == {"ok"}, {o: outcomes.count(o) for o in set(outcomes)}


async def test_an_unsent_refund_of_an_earlier_ticket_does_not_reopen_a_later_send_time(make_state, key) -> None:
    """Two admissions of 15 requests at 1,200 a minute (about 0.9 s of the rate each at the bucket's target) start 0.76 s
    apart. Refunding the first as unsent, with its grant's number, leaves the second's slot alone, so the next admission starts after it, not inside it."""
    engine = rb.PgEngine(await make_state())
    limits = rb.RateLimits(rpm=1200)

    async def admit() -> rb.Reply:
        reply = await engine.call(key, rb._args("ADMIT", limits, member="p0", cost_r=15))
        assert reply.code == ops.OK and reply.seq >= 0, reply
        return reply

    first, second = await admit(), await admit()
    assert second.seq == first.seq + 1
    await engine.call(key, rb._args("SETTLE", limits, member="p0", cost_r=-15, ok=0, epoch=-1, seq=first.seq))
    third = await admit()
    assert third.head[0] >= second.head[0] + 500_000, (second.head, third.head)


async def test_the_last_grants_unsent_refund_goes_in_the_next_batch_and_the_others_cost_nothing(make_state, key) -> None:
    """Through ``RateBucket`` on the batching engine: refunding the earlier of two tickets sends nothing; refunding the last
    sends one SETTLE with the next flush, and the next admission starts without waiting for the slot that came back."""
    engine = rb.PgEngine(await make_state())
    bucket = rb.RateBucket(key, engine, _registry(), member="pod0")
    first = await bucket.admit(rb.Cost(1, 0))
    second = await bucket.admit(rb.Cost(1, 0))
    before = rb.METRICS["embed_rate_refund_not_tail_total"]
    seen = engine.transactions
    await bucket.settle(first, None, ok=False)
    await bucket.drain()
    assert engine.transactions == seen and rb.METRICS["embed_rate_refund_not_tail_total"] == before + 1
    await bucket.settle(second, None, ok=False)
    await bucket.drain()
    assert engine.transactions == seen + 1
