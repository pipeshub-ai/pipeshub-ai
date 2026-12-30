"""Hand-back of heavy parses and the queue-age signal on a real Redis, two consumers in one group.

Needs a Redis (REDIS_IT_HOST / REDIS_IT_PORT, the messaging integration compose file's); CI runs it in the
redis-streams messaging job (`-m integration -k redis`). About five minutes in all.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import time
import uuid
from collections import Counter
from typing import TYPE_CHECKING

import pytest
from redis.asyncio import Redis

from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    RedisStreamsConfig,
)
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.messaging.redis_streams.producer import RedisStreamsProducer
from app.services.messaging.scheduling.interface import FairSchedulerConfig
from app.services.resource_governor.models import ParseTier, Pool
from tests.support.log_capture import assert_not_logged
from tests.unit.services.messaging.governor_test_helpers import make_test_governor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.messaging.config import StreamMessage

# P2 watches its pods for 90 s, P3 sleeps 63 s and P4 32 s: past the repository's default 30 s, with margin to clean up.
pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.timeout(300)]
HOST = "127.0.0.1"
PORT = 6389
FAIR = FairSchedulerConfig(enabled=True, key_fields=("orgId", "connectorId"), max_buffered_messages=50, max_per_entity_messages=50)


class Probe(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[tuple[float, str, int, str]] = []
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.lines.append((time.monotonic(), record.name, record.levelno, record.getMessage()))

    def handed(self, name: str) -> int:
        total = 0
        for _t, n, _lvl, msg in self.lines:
            if n == name and msg.startswith("Handed back "):
                total += int(msg.split()[2])
        return total

    def bad(self, name: str) -> list[str]:
        return [m for _t, n, lvl, m in self.lines if n == name and lvl >= logging.WARNING]


@pytest.fixture(autouse=True)
def _redis_endpoint(redis_available: tuple[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "HOST", redis_available[0])
    monkeypatch.setattr(module, "PORT", redis_available[1])


@pytest.fixture
async def redis_client() -> AsyncIterator[Redis]:
    client = Redis(host=HOST, port=PORT, decode_responses=True)
    try:
        await asyncio.wait_for(client.ping(), timeout=5)  # fails, never skips
        yield client
    finally:
        await client.aclose()


def _event(record_id: str, ext: str = "pdf") -> dict[str, str]:
    mime = "application/pdf" if ext == "pdf" else "text/plain"
    return {"value": json.dumps({"eventType": "newRecord", "payload": {
        "recordId": record_id, "orgId": "org-1", "connectorId": "conn-a", "extension": ext, "mimeType": mime}})}


class Worker:
    """A consumer whose heavy handler blocks until released (a pod with every heavy permit out), or finishes at once."""

    def __init__(self, label: str, stream: str, group: str, heavy_limit: int, blocks: bool) -> None:
        self.label, self.blocks = label, blocks
        self.release = threading.Event()
        self.done: list[tuple[str, float]] = []
        self.started: list[str] = []
        self.lock = threading.Lock()
        self.log = logging.getLogger(f"handback-it.{label}")
        self.governor = make_test_governor(logger_name=f"handback-it.gov.{label}")
        self.governor._registry.set(Pool.INDEX_HEAVY, heavy_limit)
        self.governor._registry.set(Pool.HEAVY_PARSE, heavy_limit)  # a pod sized for its permits has the parse slots for them
        self.config = RedisStreamsConfig(host=HOST, port=PORT, client_id=f"{group}-{label}", group_id=group, topics=[stream],
                                         batch_size=10, block_ms=200, claim_min_idle_ms=30_000)
        self.producer = RedisStreamsProducer(logging.getLogger(f"handback-it.prod.{label}"), RedisStreamsConfig(host=HOST, port=PORT, client_id=f"{group}-p-{label}"))
        self.consumer: IndexingRedisStreamsConsumer | None = None

    async def handle(self, message: StreamMessage) -> AsyncIterator[PipelineEvent]:
        heavy = message.payload.get("extension") == "pdf"
        yield PipelineEvent(event=IndexingEvent.START_PARSING, data=PipelineEventData(tier=ParseTier.HEAVY if heavy else ParseTier.LIGHT))
        with self.lock:
            self.started.append(message.payload["recordId"])
        if heavy and self.blocks:
            await asyncio.to_thread(self.release.wait)
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE)
        with self.lock:
            self.done.append((message.payload["recordId"], time.monotonic()))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE)

    async def start(self) -> None:
        await self.producer.initialize()
        self.consumer = IndexingRedisStreamsConsumer(self.log, self.config, producer=self.producer, governor=self.governor, fair_scheduler_config=FAIR)
        await self.consumer.start(self.handle)

    async def stop(self) -> None:
        self.release.set()
        if self.consumer is not None:
            await self.consumer.stop()
        await self.producer.cleanup() if hasattr(self.producer, "cleanup") else None


async def _until(pred, timeout: float) -> bool:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.1)
    return pred()


async def _until_published_free(redis_client: Redis, workers: tuple["Worker", ...], free: int, timeout: float) -> bool:
    """Wait until every worker has published ``free`` free heavy permits (what its peers read)."""
    async def published() -> list[str | None]:
        return [await redis_client.get(w.consumer._heavy_free_key(w.consumer.consumer_name)) for w in workers]  # type: ignore[union-attr]

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if await published() == [str(free)] * len(workers):
            return True
        await asyncio.sleep(0.1)
    return await published() == [str(free)] * len(workers)


def _names(stream: str, group: str) -> tuple[str, str]:
    return stream, group


@pytest.fixture
def ids() -> tuple[str, str]:
    s = uuid.uuid4().hex[:8]
    return f"handback-it-rec-{s}", f"handback-it-g-{s}"


@pytest.fixture
def probe() -> Probe:
    h = Probe()
    root = logging.getLogger("handback-it")
    level = root.level
    root.addHandler(h)
    root.setLevel(logging.DEBUG)
    try:
        yield h
    finally:
        root.removeHandler(h)
        root.setLevel(level)


async def _publish(redis_client: Redis, stream: str, group: str, n: int, prefix: str = "h") -> list[str]:
    await redis_client.xgroup_create(stream, group, id="0", mkstream=True)
    return [await redis_client.xadd(stream, _event(f"{prefix}{i}")) for i in range(n)]


async def test_p1_an_idle_peer_takes_the_braked_pods_overflow(redis_client: Redis, ids, probe: Probe) -> None:  # type: ignore[no-untyped-def]
    stream, group = ids
    await _publish(redis_client, stream, group, 10)
    a = Worker("A", stream, group, heavy_limit=2, blocks=True)
    b = Worker("B", stream, group, heavy_limit=6, blocks=False)
    try:
        await a.start()
        assert await _until(lambda: len(a.started) >= 2, 20), a.started
        # A read all ten in the batch it started two from; B joins once A reports no free heavy permit, so what B takes is
        # A's overflow.
        assert await _until_published_free(redis_client, (a,), 0, 20), "A, saturated, still publishes free heavy permits"
        await b.start()
        t_b = time.monotonic()
        await _until(lambda: len(b.done) >= 6, 60)
        snap_b = [(r, round(t - t_b, 1)) for r, t in b.done]
        snap_age = tuple(getattr(c.consumer, "queue_age", dict)() for c in (a, b))
        pend = await redis_client.xpending(stream, group)
        stuck_on_a = 10 - len(a.started) - len(b.done)
        print(f"\nP1 B processed {len(b.done)} within 60s, times since B start: {snap_b}; A started {a.started}; "
              f"left buffered/queued on A: {stuck_on_a}; handed back by A: {probe.handed('handback-it.A')}; xpending: {pend}; queue_age A/B: {snap_age}")
        a.release.set()
        await _until(lambda: len(a.done) + len(b.done) >= 10, 60)
    finally:
        await a.stop()
        await b.stop()
    seen = Counter([r for r, _ in a.done] + [r for r, _ in b.done])
    print(f"P1 final A={sorted(r for r, _ in a.done)} B={sorted(r for r, _ in b.done)} dup={[r for r, c in seen.items() if c > 1]} "
          f"xlen={await redis_client.xlen(stream)} warnings A={probe.bad('handback-it.A')[:5]} B={probe.bad('handback-it.B')[:5]}")
    assert sorted(seen) == sorted(f"h{i}" for i in range(10)), "loss"
    assert all(c == 1 for c in seen.values()), f"duplicates {seen}"
    # 10 published; the busy pod keeps its 2 running plus at most 2 waiting (its limit), so the idle peer takes the other 6
    assert len(b.done) >= 6, "the idle peer did not take the overflow"
    assert stuck_on_a <= 2, f"the busy pod holds more waiting heavy records than its limit: {stuck_on_a}"
    await redis_client.delete(stream)


async def test_p2_two_saturated_pods_do_not_ping_pong(redis_client: Redis, ids, probe: Probe) -> None:  # type: ignore[no-untyped-def]
    stream, group = ids
    await _publish(redis_client, stream, group, 16)
    a = Worker("A", stream, group, heavy_limit=2, blocks=True)
    b = Worker("B", stream, group, heavy_limit=2, blocks=True)
    ages: list[tuple[float, float, float]] = []
    handed_before, xlen_before, handed, xlen = (0, 0), 0, (0, 0), 0
    try:
        await a.start()
        assert await _until(lambda: len(a.started) >= 2, 30), a.started  # A is up and saturated before B joins
        await b.start()
        assert await _until(lambda: len(a.started) >= 2 and len(b.started) >= 2, 30), (a.started, b.started)
        # From here both pods are saturated: neither offers a free heavy permit, so no start-up hand-back can still follow.
        assert await _until_published_free(redis_client, (a, b), 0, 30), "a saturated pod still publishes free heavy permits"
        handed_before = (probe.handed("handback-it.A"), probe.handed("handback-it.B"))
        xlen_before = await redis_client.xlen(stream)
        t0 = time.monotonic()
        for _ in range(18):  # 90 s
            await asyncio.sleep(5)
            ages.append((round(time.monotonic() - t0), a.consumer.queue_age()["oldest_not_started_s"], b.consumer.queue_age()["oldest_not_started_s"]))
        handed = (probe.handed("handback-it.A"), probe.handed("handback-it.B"))
        xlen = await redis_client.xlen(stream)
        print(f"\nP2 after 90s: started A={a.started} B={b.started}; hand-backs A/B={handed}; xlen={xlen} (16 published); queue ages (t, A, B)={ages}")
        a.release.set()
        b.release.set()
        await _until(lambda: len(a.done) + len(b.done) >= 16, 90)
    finally:
        await a.stop()
        await b.stop()
    assert handed == handed_before, f"saturated fleet kept handing entries back: {handed_before} -> {handed}"
    assert xlen == xlen_before, f"stream grew while saturated: {xlen_before} -> {xlen}"
    seen = Counter([r for r, _ in a.done] + [r for r, _ in b.done])
    print(f"P2 final processed={sum(seen.values())} distinct={len(seen)} dup={[r for r, c in seen.items() if c > 1]} warnings A={probe.bad('handback-it.A')[:3]}")
    assert sorted(seen) == sorted(f"h{i}" for i in range(16)), "loss"
    assert all(c == 1 for c in seen.values()), f"duplicates {seen}"
    await redis_client.delete(stream)


async def test_p3_a_single_pod_and_a_ghost_consumer_never_cause_a_shed(redis_client: Redis, ids, probe: Probe) -> None:  # type: ignore[no-untyped-def]
    stream, group = ids
    await _publish(redis_client, stream, group, 8)
    a = Worker("A", stream, group, heavy_limit=2, blocks=True)
    try:
        await a.start()
        await asyncio.sleep(35)
        alone = probe.handed("handback-it.A")
        # A consumer of a pod that just went away (listed in XINFO CONSUMERS, idle below claim_min_idle_ms): no live peer exists.
        await redis_client.execute_command("XGROUP", "CREATECONSUMER", stream, group, "ghost-consumer")
        await asyncio.sleep(28)
        with_ghost = probe.handed("handback-it.A") - alone
        xlen = await redis_client.xlen(stream)
        print(f"\nP3 alone 35s: hand-backs={alone}; with a ghost consumer 28s: hand-backs={with_ghost}; xlen={xlen}; "
              f"consumers={[c['name'] for c in await redis_client.xinfo_consumers(stream, group)]}")
        a.release.set()
        await _until(lambda: len(a.done) >= 8, 60)
    finally:
        await a.stop()
    seen = Counter(r for r, _ in a.done)
    print(f"P3 final {dict(seen)}")
    assert alone == 0, "a single consumer shed"
    assert with_ghost == 0, "a ghost consumer made the pod shed"
    assert sorted(r for r in seen if r.startswith("h")) == sorted(f"h{i}" for i in range(8))
    await redis_client.delete(stream)


async def test_p4_a_running_record_is_not_reported_as_queued(redis_client: Redis, ids, probe: Probe, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("INDEXING_QUEUE_AGE_WARN_SECONDS", "10")
    stream, group = ids
    await _publish(redis_client, stream, group, 1)
    a = Worker("A", stream, group, heavy_limit=2, blocks=True)
    try:
        await a.start()
        assert await _until(lambda: len(a.started) == 1, 20)
        await asyncio.sleep(32)
        age = a.consumer.queue_age()
        stats_waiting = a.governor.stats().get("waiting")
        print(f"\nP4 one record running ~32s, none waiting: queue_age={age} governor waiting={stats_waiting}")
        a.release.set()
        await _until(lambda: len(a.done) == 1, 20)
    finally:
        await a.stop()
    await redis_client.delete(stream)
    assert_not_logged(probe.records, "indexing.queue_age_high")  # a running record is not reported as not started
    assert age["oldest_not_started_s"] == 0, age
