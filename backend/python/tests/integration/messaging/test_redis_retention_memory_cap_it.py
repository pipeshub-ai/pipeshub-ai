"""Stream retention at Redis's memory limit, on a real Redis that never evicts.

Redis refuses every command that adds memory (SET among them) once it is over ``maxmemory`` with
``maxmemory-policy noeviction``, which is how the chart runs the broker Redis. The retention lease is a ``SET``, so a
lapsed lease could not be taken exactly when the streams needed trimming. Renewing a held lease (``EXPIRE``), reading
group state and ``XTRIM`` are still allowed. These tests fill a small Redis to its limit and check that trimming still
runs, keeps what a consumer group still needs, and hands the lease back once memory is free.

Requires (a Redis with ``--maxmemory 24mb --maxmemory-policy noeviction`` of its own, which the tests empty):
  docker compose -f deployment/docker-compose/integration/docker-compose.integration.messaging.yml up -d redis-memcap-messaging-it redis62-memcap-messaging-it
  REDIS_IT_HOST=localhost REDIS_MEMCAP_IT_PORT=6390 REDIS62_MEMCAP_IT_PORT=6391 pytest tests/integration/messaging/test_redis_retention_memory_cap_it.py -m integration
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import TYPE_CHECKING

import pytest
from redis.asyncio import Redis
from redis.exceptions import OutOfMemoryError

from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.services.messaging.config import RedisConfig
from app.services.messaging.redis_streams.retention import StreamRetention
from app.services.redis.lease_outcome import LeaseOutcome
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# Redis 7.2 and the oldest engine the chart supports, 6.2, where a script's out-of-memory error is shaped differently.
MEMCAP_PORTS = {"redis-7.2": ("REDIS_MEMCAP_IT_PORT", "6390"), "redis-6.2": ("REDIS62_MEMCAP_IT_PORT", "6391")}
LEASE = "retention-memcap-it:leader"
STREAM = "record-events-memcap-it"
PAYLOAD = "x" * 1000
log = logging.getLogger("retention-memcap-it")


@pytest.fixture(params=list(MEMCAP_PORTS))
async def full_redis(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Redis]:
    """The capped Redis, emptied before and after. Unreachable with REDIS_IT_HOST set is a failure, not a skip."""
    host = it_backends.endpoint("REDIS_IT_HOST")
    variable, default = MEMCAP_PORTS[request.param]
    port = int(os.environ.get(variable, default))
    client = Redis(host=host, port=port, decode_responses=True)
    try:
        await asyncio.wait_for(client.ping(), timeout=10.0)
        policy = (await client.config_get("maxmemory-policy"))["maxmemory-policy"]
        limit = int((await client.config_get("maxmemory"))["maxmemory"])
    except Exception as e:
        await client.aclose()
        it_backends.unavailable("REDIS_IT_HOST", e)
    if policy != "noeviction" or not 0 < limit <= 64 * 1024 * 1024:
        await client.aclose()
        pytest.fail(f"{host}:{port} is not the capped test Redis (maxmemory={limit}, policy={policy})")
    monkeypatch.setattr(sys.modules[__name__], "_current_port", [port])  # undone with the test
    await client.flushall()
    yield client
    await client.flushall()
    await client.aclose()


_current_port = [0]  # the port of the Redis the running test uses


def _lock(owner: str) -> VectorMembershipBackfillLeaderLock:
    return VectorMembershipBackfillLeaderLock(
        log, RedisConfig(host=it_backends.endpoint("REDIS_IT_HOST"), port=_current_port[0]), owner, ttl_seconds=60, key=LEASE,
    )


async def _used(client: Redis) -> int:
    return int((await client.info("memory"))["used_memory"])


async def _fill_to_the_cap(client: Redis) -> int:
    """Add entries until Redis refuses; returns how many it took."""
    added = 0
    while True:
        pipe = client.pipeline(transaction=False)
        for _ in range(200):
            pipe.xadd(STREAM, {"d": PAYLOAD})
        results = await pipe.execute(raise_on_error=False)
        added += sum(1 for r in results if not isinstance(r, Exception))
        refused = [r for r in results if isinstance(r, Exception)]
        if refused:
            assert isinstance(refused[0], OutOfMemoryError), refused[0]
            return added


async def _settle_at_the_cap(client: Redis) -> list[str]:
    """Add entries until three in a row are refused. Used memory counts the client buffers too, so it dips under the limit
    whenever a large reply (an XRANGE of the stream) is freed: this runs after the last read, and one refusal never says
    that the next write is refused too. Returns the ids added."""
    added: list[str] = []
    refused = 0
    while refused < 3:
        try:
            added.append(await client.xadd(STREAM, {"d": PAYLOAD}))
            refused = 0
        except OutOfMemoryError:
            refused += 1
    return added


async def _consume(client: Redis, count: int, leave_pending: int) -> tuple[list[str], list[str]]:
    """Group ``g`` reads ``count`` entries and acks all but the last ``leave_pending``; returns (pending, unread)."""
    got = await client.xreadgroup("g", "c1", {STREAM: ">"}, count=count)
    delivered = [i for i, _ in got[0][1]]
    pending = delivered[len(delivered) - leave_pending:]
    await client.xack(STREAM, "g", *delivered[: len(delivered) - leave_pending])
    everything = [i for i, _ in await client.xrange(STREAM)]
    return pending, everything[len(delivered):]


async def _capped_stream(client: Redis) -> tuple[int, list[str], list[str]]:
    await client.xgroup_create(STREAM, "g", id="0", mkstream=True)
    added = await _fill_to_the_cap(client)
    pending, _ = await _consume(client, count=int(added * 0.9), leave_pending=5)
    # Acking frees memory (the pending list shrinks): fill to the refusal again, so the Redis is at its limit when the test starts.
    added += await _fill_to_the_cap(client)
    unread = [i for i, _ in await client.xrange(STREAM, min=f"({pending[-1]}")]
    extra = await _settle_at_the_cap(client)
    return added + len(extra), pending, unread + extra


async def test_redis_at_its_limit_trims_without_the_lease_and_then_gets_it_back(full_redis: Redis) -> None:
    added, pending, unread = await _capped_stream(full_redis)
    limit = int((await full_redis.config_get("maxmemory"))["maxmemory"])
    # Redis refuses a write only while used memory is above the limit, and after the fill it sits within a few hundred bytes
    # of it (client buffers move it either side), so "at its limit" is made certain: the limit goes below what is used, and
    # comes back once the first pass has freed memory.
    await full_redis.config_set("maxmemory", await _used(full_redis) - 64 * 1024)
    try:
        with pytest.raises(OutOfMemoryError):
            await full_redis.xadd(STREAM, {"d": "1"})
        assert await full_redis.exists(LEASE) == 0

        lock = _lock("a")
        assert await lock.acquire() is LeaseOutcome.MEMORY_CAPPED
        assert not await lock.try_acquire()

        retention = StreamRetention(full_redis, log, lock)
        # One approximate XTRIM removes at most 100 x stream-node-max-entries (10,000) entries, so a deep backlog takes a few passes.
        first = (await retention.trim_once([STREAM]))[STREAM]
    finally:
        await full_redis.config_set("maxmemory", limit)
    assert first > 0
    assert await _used(full_redis) < limit
    await full_redis.xadd(STREAM, {"d": "writes work again"})
    assert await lock.acquire() is LeaseOutcome.HELD

    trimmed = first
    while passed := (await retention.trim_once([STREAM]))[STREAM]:
        trimmed += passed
    acked = added - len(pending) - len(unread)
    assert trimmed >= 0.8 * acked, f"trimmed {trimmed} of {acked} acked entries"
    kept = {i for i, _ in await full_redis.xrange(STREAM)}
    assert set(pending) <= kept and set(unread) <= kept
    await lock.close()


async def test_a_lease_held_before_the_cap_is_renewed_at_it_and_a_second_replica_is_simply_not_the_holder(full_redis: Redis) -> None:
    a, b = _lock("a"), _lock("b")
    assert await a.acquire() is LeaseOutcome.HELD
    await _capped_stream(full_redis)
    assert await a.acquire() is LeaseOutcome.HELD
    assert await b.acquire() is LeaseOutcome.NOT_HELD  # held by a: not "memory capped"
    assert await full_redis.get(LEASE) == "a"
    # Only the holder's pass runs; the other is a no-op.
    assert await StreamRetention(full_redis, log, b).trim_once([STREAM]) == {}
    assert (await StreamRetention(full_redis, log, a).trim_once([STREAM]))[STREAM] > 0
    await a.close()
    await b.close()


async def test_two_unleased_passes_racing_a_consumer_keep_every_entry_a_group_still_needs(full_redis: Redis) -> None:
    added, pending, unread = await _capped_stream(full_redis)
    locks = [_lock("a"), _lock("b")]
    assert [await lock.acquire() for lock in locks] == [LeaseOutcome.MEMORY_CAPPED] * 2
    retentions = [StreamRetention(full_redis, log, lock) for lock in locks]

    # A consumer keeps reading and acking while both replicas trim, as the lease holder's group would.
    unread_ids = set(unread)
    read_later: list[str] = []

    async def consumer() -> None:
        while True:
            got = await full_redis.xreadgroup("g", "c2", {STREAM: ">"}, count=50)
            if not got:
                return
            ids = [i for i, _ in got[0][1]]
            read_later.extend(ids)
            await full_redis.xack(STREAM, "g", *ids)
            await asyncio.sleep(0)

    consumer_task = asyncio.create_task(consumer())
    for _ in range(4):
        await asyncio.gather(*(r.trim_once([STREAM]) for r in retentions))
    await consumer_task

    kept = {i for i, _ in await full_redis.xrange(STREAM)}
    assert set(pending) <= kept, "a delivered, un-acked entry was trimmed"
    assert unread_ids <= kept | set(read_later), "an unread entry was trimmed"
    assert set(read_later) == unread_ids  # the consumer saw every unread entry: none was trimmed before it read it
    assert await _used(full_redis) < int((await full_redis.config_get("maxmemory"))["maxmemory"])
    for lock in locks:
        await lock.close()


async def test_the_first_pass_at_the_cap_frees_the_whole_acked_backlog_not_one_calls_worth(full_redis: Redis) -> None:
    """One XTRIM ~ removes at most 10,000 entries; a pass repeats it, so memory is freed in one pass, not one per minute."""
    added, pending, unread = await _capped_stream(full_redis)
    acked = added - len(pending) - len(unread)
    assert acked > 12_000, "the test Redis holds too few entries to show more than one call's worth"
    lock = _lock("a")
    assert await lock.acquire() is LeaseOutcome.MEMORY_CAPPED
    trimmed = (await StreamRetention(full_redis, log, lock).trim_once([STREAM]))[STREAM]
    assert trimmed >= 0.97 * acked, f"trimmed {trimmed} of {acked} acked entries in one pass"
    kept = {i for i, _ in await full_redis.xrange(STREAM)}
    assert set(pending) <= kept and set(unread) <= kept
    await lock.close()
