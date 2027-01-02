"""A load scenario for Redis Streams retention: producers, consumers that ack, and the real retention loop.

Used by tests/integration/messaging/test_redis_retention_keeps_up_it.py (60 s, in CI) and by hand for the long runs:

  REDIS_IT_HOST=localhost REDIS_IT_PORT=6389 python -m tests.support.retention_load --rate 5000 --seconds 600 --interval 60

It writes only to streams named ``<prefix>*`` in its own database index and removes them afterwards: it never empties
a Redis. XTRIM durations come from the server's own slow log (client time includes event-loop lag), which it raises
to keep every command slower than 5 ms for the run and restores it afterwards.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import statistics
import time
import uuid
from dataclasses import dataclass, field

from redis.asyncio import Redis

from app.services.messaging.redis_streams.retention import (
    StreamRetention,
    run_retention_loop,
)
from app.services.redis.lease_outcome import LeaseOutcome
from tests.support import it_backends

log = logging.getLogger("retention-load")
DB = 9


class Held:
    async def acquire(self) -> LeaseOutcome:
        return LeaseOutcome.HELD

    async def try_acquire(self) -> bool:
        return True


@dataclass
class Scenario:
    rates: list[int] = field(default_factory=lambda: [5000])  # acked entries per second, one stream each
    idle_streams: int = 0  # retained streams with two groups and nothing to trim (they make round one cost what it does in production)
    seconds: int = 60
    interval: float = 5.0
    busy_ms: float = 0.0  # a task in the same event loop that blocks it this long every turn
    retention_enabled: bool = True
    payload: int = 200


@dataclass
class Result:
    lengths: dict[str, list[int]]  # per stream, what retention is answerable for: XLEN minus the entries not acked yet, every second
    max_xtrim_ms: float  # the longest EVAL or XTRIM row in the slow log (trim_hold_ms)
    used_mb: float


async def run(host: str, port: int, scenario: Scenario) -> Result:
    prefix = f"g35-load-{uuid.uuid4().hex[:8]}"
    client = Redis(host=host, port=port, db=DB, decode_responses=True)
    producer_client = Redis(host=host, port=port, db=DB, decode_responses=True)
    consumer_client = Redis(host=host, port=port, db=DB, decode_responses=True)
    streams = [f"{prefix}-hot{i}.0" for i in range(len(scenario.rates))]
    idle = [f"{prefix}-idle{i}.0" for i in range(scenario.idle_streams)]
    stop = asyncio.Event()
    produced = [0] * len(streams)
    acked = [0] * len(streams)
    payload = "x" * scenario.payload
    config: dict[str, str] = {}
    tasks: list[asyncio.Task[None]] = []

    async def producer() -> None:
        t0 = time.monotonic()
        while not stop.is_set():
            elapsed = time.monotonic() - t0
            pipe = producer_client.pipeline(transaction=False)
            queued = False
            for i, (s, rate) in enumerate(zip(streams, scenario.rates, strict=True)):
                due = int(elapsed * rate) - produced[i]
                for _ in range(max(0, due)):
                    pipe.xadd(s, {"d": payload})
                    queued = True
                produced[i] += max(0, due)
            if queued:
                await pipe.execute()
            await asyncio.sleep(0.05)

    async def consumer() -> None:
        while not stop.is_set():
            got = await consumer_client.xreadgroup("g", "c", dict.fromkeys(streams, ">"), count=5000, block=100)
            if got:
                pipe = consumer_client.pipeline(transaction=False)
                for name, entries in got:
                    pipe.xack(name, "g", *[i for i, _ in entries])
                await pipe.execute()
                for name, entries in got:
                    acked[streams.index(name)] += len(entries)

    async def blocker() -> None:
        while not stop.is_set():
            time.sleep(scenario.busy_ms / 1000)
            await asyncio.sleep(0)

    lengths: dict[str, list[int]] = {s: [] for s in streams}
    try:
        # Everything that changes the server is inside this scope: the slow log settings, then the streams.
        for k in ("slowlog-log-slower-than", "slowlog-max-len"):
            config[k] = (await client.config_get(k))[k]
        await client.config_set("slowlog-max-len", 2_000)
        await client.config_set("slowlog-log-slower-than", 5_000)  # 5 ms: every script or XTRIM that could matter is kept
        await client.slowlog_reset()
        for s in streams:
            await client.xgroup_create(s, "g", id="0", mkstream=True)
        for s in idle:
            await client.xadd(s, {"v": "x"})
            for g in ("a", "b"):
                await client.xgroup_create(s, g, id="$")
        tasks += [asyncio.create_task(producer()), asyncio.create_task(consumer())]
        if scenario.busy_ms:
            tasks.append(asyncio.create_task(blocker()))
        if scenario.retention_enabled:
            retention = StreamRetention(client, log, Held())
            tasks.append(asyncio.create_task(run_retention_loop(retention, streams + idle, scenario.interval)))
        t0 = time.monotonic()
        for tick in range(1, scenario.seconds + 1):
            await asyncio.sleep(max(0.0, t0 + tick - time.monotonic()))
            _raise_if_a_task_failed(tasks)
            for i, s in enumerate(streams):
                # A consumer that lags (the load generator shares the loop) holds entries nobody may trim yet.
                unacked = produced[i] - acked[i]
                lengths[s].append(max(0, int(await client.xlen(s)) - unacked))
        stop.set()
        _raise_if_a_task_failed(tasks)
        _raise_if_the_load_fell_short(streams, scenario, produced, acked)
        hold_ms = trim_hold_ms(await client.slowlog_get(2_000))
        used = int((await client.info("memory"))["used_memory"]) / 1e6
    finally:
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Each step on its own, so one that fails does not skip the others.
        if streams or idle:
            with contextlib.suppress(Exception):
                await client.delete(*streams, *idle)
        for k, v in config.items():
            with contextlib.suppress(Exception):
                await client.config_set(k, v)
        for c in (client, producer_client, consumer_client):
            with contextlib.suppress(Exception):
                await c.aclose()
    return Result(lengths, hold_ms, used)


def trim_hold_ms(slowlog: list[dict]) -> float:
    """The longest a trim held Redis, from SLOWLOG GET: an EVAL or EVALSHA row (retention runs as a script, which holds Redis
    for all of it) or an XTRIM row. redis-py returns the command as bytes even under decode_responses."""

    def name(entry: dict) -> str:
        command = entry.get("command", b"")
        text = command.decode(errors="replace") if isinstance(command, bytes) else str(command)
        return text.split(" ", 1)[0].upper()

    return max((e["duration"] for e in slowlog if name(e) in ("EVAL", "EVALSHA", "XTRIM")), default=0) / 1000


def _raise_if_a_task_failed(tasks: list[asyncio.Task[None]]) -> None:
    """A producer, consumer or retention task that stopped on an error ends the run: what it measured afterwards is not the
    stated load."""
    for t in tasks:
        if t.done() and not t.cancelled() and t.exception() is not None:
            raise RuntimeError(f"a load task stopped: {t.get_coro()}") from t.exception()


def _raise_if_the_load_fell_short(streams: list[str], scenario: Scenario, produced: list[int], acked: list[int]) -> None:
    """At least 80% of each stream's rate reached Redis, and (with no busy loop) was acknowledged, or the drain result says
    nothing about that rate. With ``busy_ms`` the consumer shares the blocked loop and lags by design: the length samples
    subtract what is not acknowledged yet, so there only the production is checked."""
    floor = 0.8 * scenario.seconds
    for s, rate, made, done in zip(streams, scenario.rates, produced, acked, strict=True):
        if made < floor * rate:
            raise RuntimeError(f"{s}: {made} entries produced in {scenario.seconds}s, under 80% of {rate}/s")
        if not scenario.busy_ms and done < floor * rate:
            raise RuntimeError(f"{s}: {done} entries acknowledged in {scenario.seconds}s, under 80% of {rate}/s")


def bound(rate: int, interval: float) -> float:
    """What a stream may hold at any sample after the first pass."""
    return rate * interval * 1.5 + 2_000


def _window_peaks(samples: list[int], window: int) -> list[int]:
    return [max(samples[i:i + window]) for i in range(0, len(samples), window)]


def violations(result: Result, scenario: Scenario) -> list[str]:
    """The gates: every sample after the first pass within the bound, and no growth between the first and last windows.

    Growth is read from the middle one of the window peaks, not the highest: one pass that a busy host ran two seconds late raises
    one peak, and growth raises them all. How high a single peak may go is what the bound is for.

    The window peaks of a healthy run differ from one another by about a second of production (the one-second sample falls
    anywhere in a pass) and, under a loop that is busy, by a second more (a pass takes longer, so the period is longer); half an
    interval of production is the slack. Growth is what this clause is for, and growth is unbounded: the code before the
    loop is 100,000 entries and more over the same minute, so the slack hides nothing. The bound above is not touched."""
    out = []
    window = max(1, int(scenario.interval))
    for (stream, series), rate in zip(result.lengths.items(), scenario.rates, strict=True):
        steady = series[window + 1:]
        if max(steady, default=0) > bound(rate, scenario.interval):
            out.append(f"{stream}: peak {max(steady)} over the bound {bound(rate, scenario.interval):.0f}")
        first, last = _window_peaks(series[window: 5 * window], window), _window_peaks(series[-4 * window:], window)
        if first and last and statistics.median(last) > statistics.median(first) + rate * scenario.interval / 2:
            out.append(f"{stream}: still growing (window peaks {last} at the end, {first} at the start)")
    if result.max_xtrim_ms > 50:
        out.append(f"a trim script or XTRIM held Redis for {result.max_xtrim_ms:.1f} ms (gate 50 ms)")
    return out


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    p = argparse.ArgumentParser()
    p.add_argument("--rate", type=int, action="append", help="acked entries per second for one stream; repeat for more streams")
    p.add_argument("--seconds", type=int, default=60)
    p.add_argument("--interval", type=float, default=5.0)
    p.add_argument("--idle-streams", type=int, default=0)
    p.add_argument("--busy-ms", type=float, default=0.0)
    p.add_argument("--no-retention", action="store_true")
    a = p.parse_args()
    scenario = Scenario(a.rate or [5000], a.idle_streams, a.seconds, a.interval, a.busy_ms, not a.no_retention)
    host = it_backends.configured("REDIS_IT_HOST")
    if host is None:  # no default host: on a shared machine it would load whatever Redis answers there
        p.error("set REDIS_IT_HOST (and REDIS_IT_PORT) to the Redis to load")
    result = asyncio.run(run(host, int(os.environ.get("REDIS_IT_PORT", "6389")), scenario))
    print("t_s," + ",".join(result.lengths))
    n = scenario.seconds
    for t in range(0, n, max(1, n // 60)):
        print(f"{t + 1}," + ",".join(str(v[t]) for v in result.lengths.values()))
    print(f"max XTRIM {result.max_xtrim_ms:.2f} ms, used {result.used_mb:.1f} MB")
    for v in violations(result, scenario):
        print("VIOLATION", v)


if __name__ == "__main__":
    main()
