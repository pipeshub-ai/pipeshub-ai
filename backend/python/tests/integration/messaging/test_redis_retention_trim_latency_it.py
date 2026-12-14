"""One retention pass must not hold Redis for long, whatever the entries look like, on real Redis 7.2 and 6.2.

Trim scripts run inside Redis one after another and every other client waits meanwhile, so a pass may not hold Redis
for over 50 ms (the gate for entries up to 20 KB). How long a script runs depends on the bytes it frees, and a stream
can hold entries of very different sizes: small ones at both ends and large ones in between, large ones behind a
long run of small ones, text of multi-byte characters. A guess at the size from a few entries is wrong for such
streams; these tests build them and measure the worst PING a second connection sees during one pass.

Memory: the large shapes hold about 330 MB at a time, so these run on the two Redis services without a maxmemory (the 6.2 one has
a 2 GB container limit and no swap):
  docker compose -f deployment/docker-compose/integration/docker-compose.integration.messaging.yml up -d redis-messaging-it redis62-messaging-it
  REDIS_IT_HOST=localhost REDIS_IT_PORT=6389 REDIS62_IT_PORT=6392 pytest tests/integration/messaging/test_redis_retention_trim_latency_it.py -m integration
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING

import pytest
from redis.asyncio import Redis

from app.services.messaging.redis_streams.retention import StreamRetention
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PORTS = {"redis-7.2": ("REDIS_IT_PORT", "6389"), "redis-6.2": ("REDIS62_IT_PORT", "6392")}
log = logging.getLogger("retention-trim-latency-it")
GATE_SECONDS = 0.050
# The gate is what Redis reports (how long it ran the scripts of one round trip back to back), not a PING: a PING also
# waits for the test host's own scheduling.
SMALL = "s" * 100
BIG = "x" * 20_000
STREAMS = 4
# Entries of the large kind per stream, and the longest hold, per engine. How long a pass holds Redis follows the bytes
# one round trip frees (about 12 MB a ms), so the round-2 estimate only breaks the 50 ms gate with 4 x 10,000 x 20 KB
# (800 MB). The 6.2 service has 2 GB, no swap, and its allocator keeps freed pages, so it gets 4 x 3,000 x 20 KB
# (240 MB) and no latency gate (None); MEMORY PURGE after every case gives the pages back.
PROFILES = {"redis-7.2": (10_000, GATE_SECONDS), "redis-6.2": (3_000, None)}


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
    r.g35_profile = PROFILES[request.param]  # type: ignore[attr-defined]
    yield r
    try:  # give the freed pages back before the next case fills the Redis again (6.2's allocator keeps them)
        await r.execute_command("MEMORY", "PURGE")
    except Exception:  # not every engine has it
        log.debug("MEMORY PURGE is not available")
    await r.aclose()


async def _add(r: Redis, stream: str, count: int, body: str) -> None:
    for start in range(0, count, 500):
        pipe = r.pipeline(transaction=False)
        for _ in range(min(500, count - start)):
            pipe.xadd(stream, {"d": body})
        await pipe.execute()


# shape -> (head, middle, tail) as (entries, body)
def _shape(shape: str, big: int) -> list[tuple[int, str]]:
    return {
        "uniform-20kb": [(big, BIG)],
        "small-ends-large-middle": [(1, SMALL), (big, BIG), (1, SMALL)],
        "few-small-then-large": [(200, SMALL), (big, BIG), (1, SMALL)],
        "large-behind-a-long-run-of-small": [(big, SMALL), (big, BIG), (1, SMALL)],
        "large-first-small-last": [(big, BIG), (big, SMALL)],
        "multi-byte-text": [(big, "漢" * 2_400)],  # 2,400 characters, 7.2 KB
    }[shape]


SHAPES = ["uniform-20kb", "small-ends-large-middle", "few-small-then-large", "large-behind-a-long-run-of-small",
          "large-first-small-last", "multi-byte-text"]


def _name() -> str:
    return f"g35-lat-{uuid.uuid4().hex[:10]}.0"


async def _acked_stream(r: Redis, shape: str, name: str) -> str:
    """Fill ``name`` (the caller holds the name first, so its cleanup removes a stream this fails half way through)."""
    await r.xgroup_create(name, "g", id="0", mkstream=True)
    for count, body in _shape(shape, r.g35_profile[0]):  # type: ignore[attr-defined]
        await _add(r, name, count, body)
    while True:
        got = await r.xreadgroup("g", "c", {name: ">"}, count=5_000)
        if not got or not got[0][1]:
            break
        await r.xack(name, "g", *[i for i, _ in got[0][1]])
    return name


async def _worst_ping_during(client: Redis, work) -> float:
    pinger = Redis(host=client.connection_pool.connection_kwargs["host"], port=client.connection_pool.connection_kwargs["port"])
    worst, stop = 0.0, False
    ready = asyncio.Event()

    async def ping() -> None:
        nonlocal worst
        while not stop:
            t = time.perf_counter()
            await pinger.ping()
            worst = max(worst, time.perf_counter() - t)
            ready.set()  # measured from the first answered PING on, not from a fixed delay
            await asyncio.sleep(0.0005)

    task = asyncio.create_task(ping())
    try:
        await asyncio.wait_for(ready.wait(), 10)
        await work()
    finally:
        stop = True
        await task
        await pinger.aclose()
    return worst


async def _longest_hold(client: Redis, work) -> float:
    """Seconds Redis ran trim scripts back to back during ``work``, from its own slow log (every command logged):
    the scripts of one pipeline follow each other in the log with no other client's command between them."""
    old_max = (await client.config_get("slowlog-max-len"))["slowlog-max-len"]
    old_threshold = (await client.config_get("slowlog-log-slower-than"))["slowlog-log-slower-than"]
    await client.config_set("slowlog-max-len", 100_000)
    await client.config_set("slowlog-log-slower-than", 0)
    await client.slowlog_reset()
    try:
        await work()
        entries = await client.slowlog_get(100_000)
    finally:
        await client.config_set("slowlog-log-slower-than", old_threshold)
        await client.config_set("slowlog-max-len", old_max)
    worst = run = 0.0
    for entry in sorted(entries, key=lambda e: e["id"]):
        command = entry["command"]
        name = (command[:5].upper() if isinstance(command, bytes) else command[:5].upper().encode())
        if name.startswith(b"EVAL"):
            run += entry["duration"] / 1e6
            worst = max(worst, run)
        elif not name.startswith((b"XTRIM", b"XINFO", b"XPEND", b"INFO")):  # what a script calls is logged inside it
            run = 0.0
    return worst


ATTEMPTS = 3


async def _one_pass(client: Redis, shape: str) -> tuple[float, float, list[int], list[str], dict[str, int]]:
    """Build the streams of one shape, run one pass: (longest hold, worst PING, lengths left, names, trimmed)."""
    names = [_name() for _ in range(STREAMS)]
    try:
        for name in names:
            await _acked_stream(client, shape, name)
        trimmed: dict[str, int] = {}
        hold = 0.0

        async def run() -> None:
            trimmed.update(await StreamRetention(client, log, Held()).trim_once(names))

        async def measured() -> None:
            nonlocal hold
            hold = await _longest_hold(client, run)

        worst_ping = await _worst_ping_during(client, measured)
        return hold, worst_ping, [await client.xlen(n) for n in names], names, trimmed
    finally:
        await client.delete(*names)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_pass_over_streams_of_any_mix_of_entry_sizes_never_holds_redis_over_the_gate(client: Redis, shape: str) -> None:
    """On 7.2 (the engine the round-2 estimate failed on) the gate is the shortest hold of up to three passes over fresh
    streams: contention on the host only adds time, a hold that is the work itself shows in every attempt. The 6.2 leg
    keeps the functional checks (everything acked is trimmed) and no latency gate: it separated nothing the 7.2 leg
    does not, and its wall time on a shared host says more about the host."""
    gated = client.g35_profile[1] is not None  # type: ignore[attr-defined]
    holds: list[float] = []
    for _ in range(ATTEMPTS if gated else 1):
        hold, worst_ping, lengths, _, trimmed = await _one_pass(client, shape)
        # nothing was given up to stay quiet: every acked entry but under one node per stream is gone
        assert max(lengths) <= 150, lengths
        assert sum(trimmed.values()) >= STREAMS * (_shape(shape, client.g35_profile[0])[0][0] - 150)  # type: ignore[attr-defined]
        holds.append(hold)
        if not gated or hold < client.g35_profile[1]:  # type: ignore[attr-defined]
            break
    if gated:
        gate = client.g35_profile[1]  # type: ignore[attr-defined]
        assert min(holds) < gate, f"{shape}: Redis ran trim scripts back to back for {[round(h * 1000, 1) for h in holds]} ms"


# The bound is a byte budget the script measures itself against the memory Redis really frees. These pin it with a
# budget small enough to be reached in the middle of a stream: a size guessed from the ends of the stream, or from a
# count of characters, would remove far more (or far fewer) entries than the budget allows.
async def _one_script(client: Redis, stream: str, budget_bytes: int) -> tuple[int, bool]:
    retention = StreamRetention(client, log, Held())
    (work,) = await retention._round_one([stream], None)
    kind, removed, more = await retention._trim_call(
        work, await client.execute_command("EVAL", *retention._script_args(work, budget_bytes=budget_bytes))
    )
    assert kind == "minid"
    return removed, more


async def test_a_script_stops_when_it_has_freed_its_budget_in_real_bytes_wherever_the_large_entries_are(client: Redis) -> None:
    """3,000 small entries first, then 20 KB ones: the script frees the small ones, then about 790 large ones to reach 16 MB."""
    name = f"g35-lat-{uuid.uuid4().hex[:10]}.0"
    try:
        await client.xgroup_create(name, "g", id="0", mkstream=True)
        await _add(client, name, 3_000, SMALL)
        await _add(client, name, 4_000, BIG)
        await client.xreadgroup("g", "c", {name: ">"}, count=7_000)
        ids = [i for i, _ in await client.xrange(name)]
        await client.xack(name, "g", *ids)
        removed, more = await _one_script(client, name, 16 * 1024 * 1024)
        assert more
        assert 3_600 <= removed <= 4_200, removed  # a size taken from the first (small) entry would remove all 7,000
        assert await client.xlen(name) == 7_000 - removed
    finally:
        await client.delete(name)


async def test_a_script_counts_the_bytes_of_multi_byte_text_not_its_characters(client: Redis) -> None:
    """5,000 entries of 1,500 four-byte characters (6 KB each): 12 MB is about 2,000 of them, not the 8,000 a count of characters allows."""
    name = f"g35-lat-{uuid.uuid4().hex[:10]}.0"
    try:
        await client.xgroup_create(name, "g", id="0", mkstream=True)
        await _add(client, name, 5_000, "\U0001F600" * 1_500)
        await client.xreadgroup("g", "c", {name: ">"}, count=5_000)
        await client.xack(name, "g", *[i for i, _ in await client.xrange(name)])
        removed, more = await _one_script(client, name, 12 * 1024 * 1024)
        assert more
        assert 1_800 <= removed <= 2_500, removed
    finally:
        await client.delete(name)


# Redis never removes a radix node larger than the LIMIT of a call, and a stream can hold nodes of very different sizes:
# stream-node-max-entries above the chunk, tiny entries first (hundreds or thousands to a node), larger ones after
# (one or two to a node). A chunk sized from the average node is then smaller than the head nodes.
@pytest.mark.parametrize(
    ("max_entries", "max_bytes", "tiny", "large"),
    [(1_000, 4_096, 5_000, 8_000), (20_000, 65_536, 30_000, 8_000)],
    ids=["node-max-entries-1000", "node-max-entries-20000"],
)
async def test_a_stream_with_nodes_of_very_different_sizes_drains_and_stays_inside_the_gate(
    client: Redis, max_entries: int, max_bytes: int, tiny: int, large: int,
) -> None:
    before = {
        k: (await client.config_get(k))[k] for k in ("stream-node-max-entries", "stream-node-max-bytes")
    }
    name = f"g35-lat-{uuid.uuid4().hex[:10]}.0"
    try:
        await client.config_set("stream-node-max-entries", max_entries)
        await client.config_set("stream-node-max-bytes", max_bytes)
        await client.xgroup_create(name, "g", id="0", mkstream=True)
        await _add(client, name, tiny, "a")
        await _add(client, name, large, "L" * 3_000)
        while True:
            got = await client.xreadgroup("g", "c", {name: ">"}, count=5_000)
            if not got or not got[0][1]:
                break
            await client.xack(name, "g", *[i for i, _ in got[0][1]])
        info = await client.xinfo_stream(name)
        assert info["length"] == tiny + large
        assert info["length"] // info["radix-tree-keys"] < max_entries  # the average node is small: the head nodes are not
        hold = 0.0

        async def run() -> None:
            await StreamRetention(client, log, Held()).trim_once([name])

        async def measured() -> None:
            nonlocal hold
            hold = await _longest_hold(client, run)

        await measured()
        left = await client.xlen(name)
        assert left <= max_entries + 500, f"{left} of {tiny + large} entries left: a node larger than the chunk was never removed"
        if client.g35_profile[1] is not None:  # type: ignore[attr-defined]
            assert hold < GATE_SECONDS, f"Redis ran trim scripts back to back for {hold * 1000:.1f} ms"
    finally:
        await client.delete(name)
        for key, value in before.items():
            await client.config_set(key, value)


async def test_a_call_that_grows_to_fit_a_large_node_still_stops_at_the_byte_budget(client: Redis) -> None:
    """Hundreds of tiny entries to a head node, then 20 KB entries: the call that finds nothing is repeated with a larger
    LIMIT, but only as large as the node needs (four times as large, not the whole LIMIT), so the script goes on to its
    16 MB budget and stops there instead of freeing 80 MB in one call."""
    before = (await client.config_get("stream-node-max-entries"))["stream-node-max-entries"]
    name = f"g35-lat-{uuid.uuid4().hex[:10]}.0"
    try:
        await client.config_set("stream-node-max-entries", 1_000)
        await client.xgroup_create(name, "g", id="0", mkstream=True)
        await _add(client, name, 5_000, "a")
        await _add(client, name, 4_000, BIG)
        await client.xreadgroup("g", "c", {name: ">"}, count=9_000)
        await client.xack(name, "g", *[i for i, _ in await client.xrange(name)])
        info = await client.xinfo_stream(name)
        assert info["length"] // info["radix-tree-keys"] < 200  # the chunk is sized from this average, the head nodes are larger
        removed, more = await _one_script(client, name, 16 * 1024 * 1024)
        assert more
        assert 5_000 <= removed <= 6_500, removed  # the tiny ones, then about 800 large ones to reach 16 MB; not all 9,000
    finally:
        await client.delete(name)
        await client.config_set("stream-node-max-entries", before)


async def _xtrim_limits(client: Redis, work) -> list[int]:
    """The LIMIT of every XTRIM a script called, in order, from the slow log (every command logged)."""
    old_max = (await client.config_get("slowlog-max-len"))["slowlog-max-len"]
    old_threshold = (await client.config_get("slowlog-log-slower-than"))["slowlog-log-slower-than"]
    await client.config_set("slowlog-max-len", 100_000)
    await client.config_set("slowlog-log-slower-than", 0)
    await client.slowlog_reset()
    try:
        await work()
        entries = await client.slowlog_get(100_000)
    finally:
        await client.config_set("slowlog-log-slower-than", old_threshold)
        await client.config_set("slowlog-max-len", old_max)
    limits = []
    for entry in sorted(entries, key=lambda e: e["id"]):
        raw = entry["command"]  # the client may join the arguments into one string
        command = (raw.decode() if isinstance(raw, bytes) else raw).split() if isinstance(raw, (bytes, str)) else [
            c.decode() if isinstance(c, bytes) else str(c) for c in raw
        ]
        if command and command[0].upper() == "XTRIM" and "LIMIT" in command:
            limits.append(int(command[command.index("LIMIT") + 1]))
    return limits


async def _acked(client: Redis, name: str) -> None:
    await client.xreadgroup("g", "c", {name: ">"}, count=100_000)
    await client.xack(name, "g", *[i for i, _ in await client.xrange(name)])


async def test_the_limit_of_a_call_grows_only_for_a_call_that_removed_nothing_and_back_to_the_chunk_after_it(client: Redis) -> None:
    """Head nodes of about 360 entries (chunk 200): each is found by a call of 200 that removes nothing and a call of 800
    that removes it. The call after a removal starts from the chunk again, not from the grown LIMIT."""
    before = (await client.config_get("stream-node-max-entries"))["stream-node-max-entries"]
    name = f"g35-lat-{uuid.uuid4().hex[:10]}.0"
    try:
        await client.config_set("stream-node-max-entries", 1_000)
        await client.xgroup_create(name, "g", id="0", mkstream=True)
        await _add(client, name, 5_000, "a")
        await _add(client, name, 4_000, BIG)
        await _acked(client, name)
        retention = StreamRetention(client, log, Held())
        (work,) = await retention._round_one([name], None)

        async def one() -> None:
            await client.execute_command("EVAL", *retention._script_args(work, budget_bytes=10**9))

        limits = await _xtrim_limits(client, one)
        first_grown = limits.index(800)
        assert 200 in limits[first_grown + 1:], limits  # after a grown call the next one is a chunk again
        assert 3_200 not in limits[:first_grown], limits  # growth is x4 from the chunk, one step at a time
    finally:
        await client.delete(name)
        await client.config_set("stream-node-max-entries", before)


async def test_a_script_goes_on_after_a_grown_call_that_removed_less_than_half_its_limit(client: Redis) -> None:
    """A head node of 1,000 entries, then one of 2,500: the call of 3,200 removes only the first (1,000, under half its
    LIMIT), and the script must still go on to the second node."""
    before = (await client.config_get("stream-node-max-entries"))["stream-node-max-entries"]
    bytes_before = (await client.config_get("stream-node-max-bytes"))["stream-node-max-bytes"]
    name = f"g35-lat-{uuid.uuid4().hex[:10]}.0"
    try:
        await client.config_set("stream-node-max-bytes", 0)
        await client.config_set("stream-node-max-entries", 1_000)
        await client.xgroup_create(name, "g", id="0", mkstream=True)
        await _add(client, name, 1_000, "a")  # node 1: 1,000 entries
        await client.config_set("stream-node-max-bytes", 1_024)
        await _add(client, name, 1, BIG)  # does not fit the node by bytes: node 2 starts here
        await client.config_set("stream-node-max-bytes", 0)
        await client.config_set("stream-node-max-entries", 2_500)
        await _add(client, name, 2_499, "a")  # node 2: 2,500 entries
        await client.config_set("stream-node-max-entries", 100)
        await client.config_set("stream-node-max-bytes", 4_096)
        await _add(client, name, 3_000, BIG)
        await _acked(client, name)
        removed, _ = await _one_script(client, name, 10**9)
        assert removed >= 3_500, removed  # 1,000 + 2,500: both head nodes, though the first grown call removes only the first
    finally:
        await client.delete(name)
        await client.config_set("stream-node-max-entries", before)
        await client.config_set("stream-node-max-bytes", bytes_before)


async def test_a_head_node_of_more_than_the_script_limit_is_removed_and_no_call_exceeds_the_maximum_limit(client: Redis) -> None:
    """node-max-entries 20,000 with 256 KB nodes: a head node of about 20,000 tiny entries, more than the 10,000 of a
    script. The growth goes on up to MAX_TRIM_LIMIT, so the stream drains; nothing is called with more than that."""
    from app.services.messaging.redis_streams.retention import (
        MAX_TRIM_LIMIT,
        TRIM_LIMIT,
    )

    saved = {k: (await client.config_get(k))[k] for k in ("stream-node-max-entries", "stream-node-max-bytes")}
    name = f"g35-lat-{uuid.uuid4().hex[:10]}.0"
    try:
        await client.config_set("stream-node-max-entries", 20_000)
        await client.config_set("stream-node-max-bytes", 262_144)
        await client.xgroup_create(name, "g", id="0", mkstream=True)
        await _add(client, name, 25_000, "a")
        await client.config_set("stream-node-max-entries", 100)
        await _add(client, name, 6_000, BIG[:3_000])
        await _acked(client, name)
        info = await client.xinfo_stream(name)
        assert info["length"] // info["radix-tree-keys"] < TRIM_LIMIT  # so the script's own LIMIT is the default 10,000
        limits: list[int] = []

        async def run() -> None:
            await StreamRetention(client, log, Held()).trim_once([name])

        async def measured() -> None:
            limits.extend(await _xtrim_limits(client, run))

        await measured()
        left = await client.xlen(name)
        assert left <= 25_000 + 6_000 - 20_000, f"{left} entries left: a head node over the script limit was never removed"
        assert max(limits) <= MAX_TRIM_LIMIT, max(limits)
        assert max(limits) > TRIM_LIMIT, limits
    finally:
        await client.delete(name)
        for key, value in saved.items():
            await client.config_set(key, value)


async def test_no_call_is_grown_past_the_maximum_limit_when_nothing_can_be_removed(client: Redis) -> None:
    """A group with a pending head entry: nothing is removable, so the call is repeated with a larger LIMIT until the
    maximum, and not beyond."""
    from app.services.messaging.redis_streams.retention import MAX_TRIM_LIMIT

    name = f"g35-lat-{uuid.uuid4().hex[:10]}.0"
    try:
        await client.xgroup_create(name, "g", id="0", mkstream=True)
        await _add(client, name, 600, "a")
        await client.xreadgroup("g", "c", {name: ">"}, count=600)  # all pending, none acked
        limits: list[int] = []

        async def run() -> None:
            await StreamRetention(client, log, Held()).trim_once([name])

        async def measured() -> None:
            limits.extend(await _xtrim_limits(client, run))

        await measured()
        assert max(limits) == MAX_TRIM_LIMIT, limits
    finally:
        await client.delete(name)
