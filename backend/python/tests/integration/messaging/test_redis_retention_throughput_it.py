"""Stream retention keeps up with the ack rate, on real Redis 7.2 and 6.2.

One ``XTRIM ~`` removes at most its LIMIT (10,000 entries by default), and a pass used to make one call per stream, so a
stream acked faster than 10,000 per interval grew without bound. A pass now repeats the call while it hits the cap.
The tests use a stream of their own (a unique name, removed afterwards) and never empty the Redis.

Requires (the messaging compose services; ports as in backend-matrix.yml):
  docker compose -f deployment/docker-compose/integration/docker-compose.integration.messaging.yml up -d redis-messaging-it redis62-memcap-messaging-it
  REDIS_IT_HOST=localhost REDIS_IT_PORT=6389 REDIS62_MEMCAP_IT_PORT=6391 pytest tests/integration/messaging/test_redis_retention_throughput_it.py -m integration
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from typing import TYPE_CHECKING, Never

import pytest
from redis.asyncio import Redis

from app.services.messaging.redis_streams.retention import StreamRetention
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PORTS = {"redis-7.2": ("REDIS_IT_PORT", "6389"), "redis-6.2": ("REDIS62_MEMCAP_IT_PORT", "6391")}
log = logging.getLogger("retention-throughput-it")
ACKED = 60_000  # six calls' worth at the default LIMIT


class Held:
    async def acquire(self) -> object:
        from app.services.redis.lease_outcome import LeaseOutcome

        return LeaseOutcome.HELD

    async def try_acquire(self) -> bool:
        return True


@pytest.fixture(params=list(PORTS))
async def client(request: pytest.FixtureRequest) -> AsyncIterator[Redis]:
    host = it_backends.endpoint("REDIS_IT_HOST")
    variable, default = PORTS[request.param]
    r = Redis(host=host, port=int(os.environ.get(variable, default)), decode_responses=True)
    try:
        await asyncio.wait_for(r.ping(), timeout=10.0)
    except Exception as e:
        await r.aclose()
        it_backends.unavailable("REDIS_IT_HOST", e)
    yield r
    await r.aclose()


@pytest.fixture
async def stream(client: Redis) -> AsyncIterator[str]:
    name = f"g35-it-{uuid.uuid4().hex[:12]}.0"
    yield name
    # Tests derive more keys from the name (f"{name}-end", ...): teardown removes them too, also when a test fails.
    await client.delete(name, *[k async for k in client.scan_iter(match=f"{name}-*")])


async def _backlog(client: Redis, stream: str, acked: int, pending: int = 5, unread: int = 5) -> tuple[list[str], list[str]]:
    await client.xgroup_create(stream, "g", id="0", mkstream=True)
    ids: list[str] = []
    for start in range(0, acked + pending, 5000):
        pipe = client.pipeline(transaction=False)
        for i in range(start, min(acked + pending, start + 5000)):
            pipe.xadd(stream, {"v": str(i)})
        ids += await pipe.execute()
    while True:
        got = await client.xreadgroup("g", "c", {stream: ">"}, count=10_000)
        if not got:
            break
    await client.xack(stream, "g", *ids[:acked])
    later = [await client.xadd(stream, {"v": f"unread{i}"}) for i in range(unread)]
    return ids[acked:], later


class Spy:
    """Counts the trims (script runs) a pass sends, as the arguments they carried."""

    def __init__(self, inner: Redis) -> None:
        self._inner, self.trims = inner, []

    def _note(self, args: tuple) -> None:
        if args and args[0] == "EVAL":
            mode, limit = args[4], int(args[5])
            self.trims.append({"mode": mode, "limit": limit or None, "approximate": mode != "exact"})

    def pipeline(self, transaction: bool = False) -> object:
        pipe = self._inner.pipeline(transaction=transaction)
        outer, real = self, pipe.execute_command

        def execute_command(*a: object, **k: object) -> object:
            outer._note(a)
            return real(*a, **k)

        pipe.execute_command = execute_command
        return pipe

    async def execute_command(self, *a: object, **k: object) -> object:
        self._note(a)
        return await self._inner.execute_command(*a, **k)

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


async def test_one_pass_clears_a_backlog_of_six_calls_and_keeps_pending_and_unread(client: Redis, stream: str) -> None:
    pending, unread = await _backlog(client, stream, ACKED)
    spy = Spy(client)
    trimmed = (await StreamRetention(spy, log, Held()).trim_once([stream]))[stream]
    kept = [i for i, _ in await client.xrange(stream)]
    assert set(pending) <= set(kept) and set(unread) <= set(kept)
    assert len(kept) <= len(pending) + len(unread) + 200, f"{len(kept)} entries left of {ACKED}"  # under one node
    assert trimmed >= ACKED - 200
    assert len(spy.trims) >= 6 and all(k.get("limit") == 10_000 for k in spy.trims)


async def test_limit_is_accepted_with_approximate_trimming_for_minid_and_maxlen_and_a_capped_call_is_within_a_node(
    client: Redis, stream: str,
) -> None:
    pipe = client.pipeline(transaction=False)
    for i in range(30_000):
        pipe.xadd(stream, {"v": "x"}, id=f"{1000 + i}-0")
    await pipe.execute()
    removed = await client.execute_command("XTRIM", stream, "MINID", "~", "40000-0", "LIMIT", 10_000)
    assert 10_000 - 100 <= removed <= 10_000
    removed = await client.execute_command("XTRIM", stream, "MAXLEN", "~", 100, "LIMIT", 10_000)
    assert 10_000 - 100 <= removed <= 10_000
    # without LIMIT the default is the same 100 x stream-node-max-entries
    removed = await client.execute_command("XTRIM", stream, "MINID", "~", "40000-0")
    assert 10_000 - 100 <= removed <= 10_000


async def test_a_stream_shorter_than_one_call_gets_one_call(client: Redis, stream: str) -> None:
    await _backlog(client, stream, 3_000)
    spy = Spy(client)
    await StreamRetention(spy, log, Held()).trim_once([stream])
    assert len(spy.trims) == 1


async def test_nodes_larger_than_the_default_limit_still_drain_without_config_access(client: Redis, stream: str) -> None:
    previous = {k: (await client.config_get(k))[k] for k in ("stream-node-max-entries", "stream-node-max-bytes")}
    try:
        await client.config_set("stream-node-max-entries", 20_000)
        await client.config_set("stream-node-max-bytes", 0)
        pending, unread = await _backlog(client, stream, 50_000)

        class NoConfig(Spy):
            async def config_get(self, *a, **k) -> Never:
                raise AssertionError("retention must not need CONFIG")

        trimmed = (await StreamRetention(NoConfig(client), log, Held()).trim_once([stream]))[stream]
        assert trimmed >= 20_000, f"trimmed {trimmed}; a node larger than LIMIT is never removed"
        kept = {i for i, _ in await client.xrange(stream)}
        assert set(pending) <= kept and set(unread) <= kept
    finally:
        for k, v in previous.items():
            await client.config_set(k, v)


async def test_the_age_trim_of_an_external_stream_is_bounded_and_ends_with_an_exact_call(client: Redis, stream: str) -> None:
    now_ms = 2_000_000_000_000
    pipe = client.pipeline(transaction=False)
    for i in range(40_000):
        pipe.xadd(stream, {"v": "x"}, id=f"{now_ms - 100_000_000 + i}-0")
    await pipe.execute()
    spy = Spy(client)
    r = StreamRetention(spy, log, Held(), clock=lambda: now_ms / 1000)
    await r.trim_once([stream], {stream: 1_000})
    assert await client.xlen(stream) == 0
    approx = [k for k in spy.trims if k.get("approximate", True)]
    exact = [k for k in spy.trims if k.get("approximate") is False]
    assert len(approx) >= 4 and all(k.get("limit") == 10_000 for k in approx) and len(exact) == 1


async def _plain(client: Redis, stream: str, n: int) -> list[str]:
    pipe = client.pipeline(transaction=False)
    for i in range(n):
        pipe.xadd(stream, {"v": str(i)})
    return await pipe.execute()


async def test_the_trim_script_decides_for_every_shape_of_group_the_servers_report(client: Redis, stream: str) -> None:
    """A group made at ``$`` with no consumer is behind nothing (MINID); one made at ``0`` with none reads nothing (capped
    by length); a group made at ``0`` beside one that has read holds everything back (nothing trimmed); no group: capped."""
    retention = StreamRetention(client, log, Held(), no_group_maxlen=100)

    at_end = f"{stream}-end"
    await _plain(client, at_end, 3_000)
    await client.xgroup_create(at_end, "g", id="$")
    assert (await retention.trim_once([at_end]))[at_end] >= 2_800
    assert await client.xlen(at_end) <= 200

    unread = f"{stream}-unread"
    await _plain(client, unread, 3_000)
    await client.xgroup_create(unread, "g", id="0")
    assert (await retention.trim_once([unread]))[unread] >= 2_700
    assert await client.xlen(unread) <= 300

    held_back = f"{stream}-held"
    ids = await _plain(client, held_back, 3_000)
    await client.xgroup_create(held_back, "read", id="0")
    await client.xreadgroup("read", "c", {held_back: ">"}, count=3_000)
    await client.xack(held_back, "read", *ids)
    await client.xgroup_create(held_back, "late", id="0")
    assert (await retention.trim_once([held_back])).get(held_back, 0) == 0
    assert await client.xlen(held_back) == 3_000

    bare = f"{stream}-bare"
    await _plain(client, bare, 3_000)
    assert (await retention.trim_once([bare]))[bare] >= 2_700

    assert await retention.trim_once([f"{stream}-missing"]) == {}  # no such stream: skipped, nothing raised
    await client.delete(at_end, unread, held_back, bare)


class Interposed(Spy):
    """Runs ``act`` once, right before the first trim of a pass: the trim script in a pipeline or a bare XTRIM (the code
    before the script), so the same test fails on that code for the right reason."""

    def __init__(self, inner: Redis, act) -> None:
        super().__init__(inner)
        self._act, self.acted = act, False

    async def _once(self) -> None:
        if not self.acted:
            self.acted = True
            await self._act(self._inner)

    def pipeline(self, transaction: bool = False) -> object:
        pipe = super().pipeline(transaction)
        outer, execute = self, pipe.execute

        async def run(raise_on_error: bool = True) -> list:
            if any(c[0][0] in ("EVAL", "XTRIM") for c in pipe.command_stack):
                await outer._once()
            return await execute(raise_on_error=raise_on_error)

        pipe.execute = run
        return pipe

    async def xtrim(self, *a: object, **k: object) -> object:
        await self._once()
        return await self._inner.xtrim(*a, **k)


async def test_a_group_created_between_the_reads_and_the_trim_loses_nothing_on_real_redis(client: Redis, stream: str) -> None:
    await _backlog(client, stream, 20_000)

    async def create(r: Redis) -> None:
        await r.xgroup_create(stream, "late", id="0")

    await StreamRetention(Interposed(client, create), log, Held()).trim_once([stream])
    assert await client.xlen(stream) == 20_000 + 5 + 5  # the new group has read nothing: nothing may go


async def test_a_consumer_joining_an_unread_stream_between_the_reads_and_the_trim_keeps_what_it_was_given(
    client: Redis, stream: str,
) -> None:
    await _plain(client, stream, 5_000)
    await client.xgroup_create(stream, "g", id="0")  # nobody has joined: the stream is capped by length when read

    async def join(r: Redis) -> None:
        await r.xreadgroup("g", "c", {stream: ">"}, count=500)

    await StreamRetention(Interposed(client, join), log, Held(), no_group_maxlen=100).trim_once([stream])
    pending = [e["message_id"] for e in await client.xpending_range(stream, "g", "-", "+", 1_000)]
    present = {i for i, _ in await client.xrange(stream)}
    assert len(pending) == 500 and set(pending) <= present


async def test_a_group_with_no_consumer_but_a_cursor_past_the_start_holds_back_what_it_has_not_read(
    client: Redis, stream: str,
) -> None:
    """Unread means no consumer AND no cursor past the start: a group made in the middle of the stream, or one whose
    consumer was deleted, is to read everything after its cursor."""
    ids = await _plain(client, stream, 3_000)
    await client.xgroup_create(stream, "mid", id=ids[1_000])
    await StreamRetention(client, log, Held(), no_group_maxlen=100).trim_once([stream])
    assert set(ids[1_001:]) <= {i for i, _ in await client.xrange(stream)}

    other = f"{stream}-gone"
    ids = await _plain(client, other, 3_000)
    await client.xgroup_create(other, "g", id="0")
    await client.xreadgroup("g", "gone", {other: ">"}, count=1_000)
    await client.xgroup_delconsumer(other, "g", "gone")
    await StreamRetention(client, log, Held(), no_group_maxlen=100).trim_once([other])
    assert set(ids[1_000:]) <= {i for i, _ in await client.xrange(other)}
    await client.delete(other)


async def test_a_consumer_joining_between_the_main_trim_and_the_age_trim_keeps_its_pending_entries(
    client: Redis, stream: str,
) -> None:
    now_ms = 2_000_000_000_000
    pipe = client.pipeline(transaction=False)
    for i in range(30_000):
        pipe.xadd(stream, {"v": "x"}, id=f"{now_ms - 100_000_000 + i}-0")
    await pipe.execute()

    class Joins(Spy):
        joined = False

        def pipeline(self, transaction: bool = False) -> object:
            pipe = super().pipeline(transaction)
            outer, execute = self, pipe.execute

            async def run(raise_on_error: bool = True) -> list:
                trims = any(c[0][0] == "EVAL" for c in pipe.command_stack)
                out = await execute(raise_on_error=raise_on_error)
                if not outer.joined and trims:
                    outer.joined = True  # after the main trim, before the age trim
                    await outer._inner.xgroup_create(stream, "g", id="0")
                    await outer._inner.xreadgroup("g", "c", {stream: ">"}, count=500)
                return out

            pipe.execute = run
            return pipe

    await StreamRetention(Joins(client), log, Held(), clock=lambda: now_ms / 1000).trim_once([stream], {stream: 1_000})
    pending = [e["message_id"] for e in await client.xpending_range(stream, "g", "-", "+", 1_000)]
    present = {i for i, _ in await client.xrange(stream)}
    assert len(pending) == 500 and set(pending) <= present


async def test_retention_works_on_a_redis_that_replicates_scripts_by_their_commands(client: Redis, stream: str) -> None:
    """Redis 6.2 can be set to replicate a script verbatim, and then refuses a write after a non-deterministic command: the
    script must ask for replication of its effects (a no-op where that is the only way, from 7)."""
    previous = None
    with contextlib.suppress(Exception):  # the setting is gone from 7
        previous = (await client.config_get("lua-replicate-commands"))["lua-replicate-commands"]
    if previous:
        await client.config_set("lua-replicate-commands", "no")
    try:
        await _backlog(client, stream, 30_000)
        trimmed = (await StreamRetention(client, log, Held()).trim_once([stream])).get(stream, 0)
        assert trimmed >= 29_000
    finally:
        if previous:
            await client.config_set("lua-replicate-commands", previous)
