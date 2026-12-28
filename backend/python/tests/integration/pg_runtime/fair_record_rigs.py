"""One rig per broker, each the real producer path and the real indexing consumer, running the world's handler.

Redis lives in its own database (13) so the lane map of `record-events` does not meet anyone else's; its keys are removed by
scanning that database for the names these tests made. Postgres and Kafka names carry the `recev-` prefix.
"""
from __future__ import annotations

import contextlib
import importlib
import logging
import os
from typing import TYPE_CHECKING, Any

from app.services.messaging.cleanup_lane import CLEANUP_EVENT_TYPES
from app.services.messaging.config import (
    MessageBrokerType,
    RedisConfig,
    RedisStreamsConfig,
)
from app.services.messaging.scheduling.interface import FairSchedulerConfig

if TYPE_CHECKING:
    import pytest

    from tests.integration.pg_runtime.fair_record_world import World

LOG = logging.getLogger("recev-rig")
RDB = 13
NO_LEASE = bool(os.environ.get("RECORD_EVENTS_NO_LEASE"))  # mutation check: no cluster-wide lease, so the overlap assertions must fire
PRIORITY = "record-events-priority"


class Lossy:
    """A lease manager that can be told to lose a pool's lease at its next renewal (the holder stalled past its term and another run took over)."""

    def __init__(self, inner: Any, revoked: set[str]) -> None:  # noqa: ANN401
        self.inner, self.revoked = inner, revoked

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self.inner, name)

    async def renew(self, pool: str, owner: str, lease_seconds: float) -> bool:
        if pool in self.revoked:
            await self.inner.release(pool, owner)
            return False
        return await self.inner.renew(pool, owner, lease_seconds)

    async def renew_many(self, leases: Any, lease_seconds: float) -> dict:  # noqa: ANN401
        leases = list(leases)
        lost = [(p, o) for p, o in leases if p in self.revoked]
        for p, o in lost:
            await self.inner.release(p, o)
        out = await self.inner.renew_many([x for x in leases if x not in lost], lease_seconds)
        out.update(dict.fromkeys(lost, False))
        return out


def fair() -> FairSchedulerConfig:
    return FairSchedulerConfig(
        enabled=True, key_fields=("orgId", "connectorId"), default_quantum=1, max_buffered_messages=200,
        max_per_entity_messages=50, max_dwell_seconds=900.0, parallel_partitions=True,
    )


class Rig:
    kind = "?"
    topic = ""
    priority_topic = ""
    revoked: set[str]

    def _lease_env(self, monkeypatch: Any) -> None:  # noqa: ANN401
        self.revoked = set()
        monkeypatch.setenv("INDEXING_CONCURRENCY_LEASE_SECONDS", "3")
        monkeypatch.setenv("INDEXING_CONCURRENCY_RENEW_INTERVAL_SECONDS", "0.5")

    async def revoke(self, record_id: str) -> None:
        """Another run takes the record's lease away: its row/key is removed from the lease store (the holder finds out at its next renewal)."""
        raise NotImplementedError

    async def start(self, world: World, replicas: int = 1, *, priority: bool = False) -> None: ...
    async def publish(self, event_type: str, payload: dict[str, Any], *, priority: bool = False) -> None: ...
    async def drained(self) -> bool: ...
    async def stop(self) -> None: ...


class PgRig(Rig):
    kind = "postgres"

    async def revoke(self, record_id: str) -> None:
        import asyncpg

        con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            n = await con.execute("DELETE FROM platform.kv_entries WHERE key LIKE $1", f"state:lease:record:{record_id}:%")
            LOG.info("revoked lease of %s: %s", record_id, n)
        finally:
            await con.close()

    def __init__(self, runtime: object, sfx: str, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.services.messaging.postgres.queue import PgQueue

        self.runtime, self.sfx = runtime, sfx
        self.topic, self.priority_topic = f"recev-rec-{sfx}", f"recev-prio-{sfx}"
        self.group = f"recev-idx-{sfx}"
        monkeypatch.setenv("PG_QUEUE_ORDERED_TOPICS", f"{self.topic},{self.priority_topic}")
        self._lease_env(monkeypatch)
        monkeypatch.setenv("PG_QUEUE_RETRY_BASE_S", "0.2")
        monkeypatch.setenv("MAX_DELIVERY_ATTEMPTS", "3")
        self.queue = PgQueue(runtime)
        self.consumers: list[Any] = []

    async def start(self, world: World, replicas: int = 1, *, priority: bool = True) -> None:
        from app.services.messaging.consumer_concurrency import PriorityLane
        from app.services.messaging.postgres.consumer import PgMessagingConsumer
        from app.services.messaging.postgres.producer import PgMessagingProducer
        from app.services.pg_runtime import RuntimeDb
        from app.services.pg_state import PgLeaseManager, PgState

        topics = [self.topic] + ([self.priority_topic] if priority else [])
        for t in topics:
            await self.queue.ensure_group(t, self.group, from_start=False)
        self.producer = PgMessagingProducer(LOG, queue=self.queue)
        for i in range(replicas):
            q = self.queue if i == 0 else type(self.queue)(RuntimeDb())
            c = PgMessagingConsumer(
                LOG, RedisStreamsConfig(topics=[self.topic], group_id=self.group, client_id=f"recev-{self.sfx}-{i}", batch_size=20, block_ms=100),
                indexing=True, queue=q, concurrency_manager=None if NO_LEASE else Lossy(PgLeaseManager(PgState(q.rt)), self.revoked),
            )
            self.consumers.append(c)
            await c.start(world.message_handler())
        if priority:
            q = type(self.queue)(RuntimeDb())
            c = PgMessagingConsumer(
                LOG, RedisStreamsConfig(topics=[self.priority_topic], group_id=self.group, client_id=f"recev-{self.sfx}-p", batch_size=20, block_ms=100),
                indexing=True, queue=q, concurrency_manager=None if NO_LEASE else Lossy(PgLeaseManager(PgState(q.rt)), self.revoked),
                priority_lane=PriorityLane(heavy_limit=2, light_limit=4, workers=1),  # its own slots, as in production and the other two rigs
            )
            self.consumers.append(c)
            await c.start(world.message_handler())

    async def publish(self, event_type: str, payload: dict[str, Any], *, priority: bool = False) -> None:
        priority = priority or event_type in CLEANUP_EVENT_TYPES  # as CleanupLaneProducer routes them in production
        await self.producer.send_event(self.priority_topic if priority else self.topic, event_type, payload, key=payload.get("recordId"))

    async def publish_raw(self, topic: str, key: str | None, message: dict[str, Any]) -> None:
        await self.producer.send_messages(topic, [(key, message)])

    async def counts(self) -> dict[str, int]:
        db = await self.runtime.db()
        async with db.runtime_uow() as tx:
            rows = await tx.fetch(
                "/* pipeshub:test.record_events */ SELECT status, count(*) AS n FROM platform.queue_deliveries WHERE topic = ANY($1::text[]) GROUP BY status",
                [self.topic, self.priority_topic],
            )
        return {r["status"]: r["n"] for r in rows}

    async def drained(self) -> bool:
        c = await self.counts()
        return not any(k != "dead" for k in c)

    drained_or_dead = drained

    async def stop(self) -> None:
        for c in self.consumers:
            try:
                await c.stop()
            except Exception:
                LOG.exception("stop")
        for t in (self.topic, self.priority_topic):
            with contextlib.suppress(Exception):
                await self.queue.drop_group(t, self.group)
        db = await self.runtime.db()
        async with db.runtime_uow(write=True) as tx:  # only this test's own topics
            await tx.execute("/* pipeshub:test.record_events.clean */ DELETE FROM platform.queue_deliveries WHERE topic = ANY($1::text[])", [self.topic, self.priority_topic])
        with contextlib.suppress(Exception):
            await self.queue.sweep()


class _RedisLeaseStealer:
    async def revoke(self, record_id: str) -> None:
        from redis.asyncio import Redis

        url = os.environ["REDIS_RUNTIME_TEST_URL"]
        host, port = url.rsplit(":", 1)
        db0 = Redis(host=host, port=int(port), db=0)
        try:
            keys = [k async for k in db0.scan_iter(f"{self.prefix}*")]  # only this test's own prefix
            hit = [k for k in keys if f"record:{record_id}".encode() in k]
            LOG.info("revoking %s: %d lease keys under the prefix, %d for the record", record_id, len(keys), len(hit))
            for k in hit:
                await db0.delete(k)
        finally:
            await db0.aclose()


class RedisRig(_RedisLeaseStealer, Rig):
    kind = "redis"

    def __init__(self, sfx: str, monkeypatch: pytest.MonkeyPatch) -> None:
        url = os.environ["REDIS_RUNTIME_TEST_URL"]
        self.host, port = url.rsplit(":", 1)
        self.port = int(port)
        self.sfx = sfx
        self.topic, self.priority_topic = "record-events", PRIORITY  # the lane map is kept for this topic name only (db 13 keeps it private)
        self.group = f"recev-idx-{sfx}"
        self.prefix = f"recev:{sfx}"
        self._lease_env(monkeypatch)
        monkeypatch.setattr(importlib.import_module("app.services.messaging.lanes.assignment"), "_shared", {})
        monkeypatch.setenv("FAIR_SCHEDULING_LANED_TOPICS", self.topic)
        monkeypatch.setenv("FAIR_SCHEDULING_LANE_COUNT", "8")
        monkeypatch.setenv("FAIR_SCHEDULING_LANE_ASSIGNMENT", "assigned")
        self.consumers: list[Any] = []
        self.managers: list[Any] = []
        self.world: World | None = None

    def _config(self, topics: list[str], client: str) -> RedisStreamsConfig:
        return RedisStreamsConfig(host=self.host, port=self.port, db=RDB, topics=topics, group_id=self.group, client_id=client,
                                  batch_size=20, block_ms=100, claim_min_idle_ms=2000)

    async def start(self, world: World, replicas: int = 1, *, priority: bool = True) -> None:
        from redis.asyncio import Redis

        from app.services.messaging.distributed_concurrency import (
            DistributedConcurrencyManager,
        )
        from app.services.messaging.messaging_factory import (
            MessagingFactory,
            lane_topics_for,
        )
        from app.services.messaging.redis_streams.indexing_consumer import (
            IndexingRedisStreamsConsumer,
        )
        from app.services.messaging.retry_manager import RetryManager

        self.world = world
        self.client = Redis(host=self.host, port=self.port, db=RDB, decode_responses=True)
        self.retry = RetryManager(LOG, redis_config=RedisConfig(host=self.host, port=self.port, db=RDB))
        await self.retry.initialize()
        self.producer = MessagingFactory.create_producer(LOG, self._config([self.topic], f"recev-{self.sfx}-prod"), MessageBrokerType.REDIS)
        await self.producer.initialize()
        # a first event of every connector the test will use is published by the test before `start_consumers`
        self._lane_topics = lane_topics_for
        self._make = IndexingRedisStreamsConsumer
        self._replicas, self._priority = replicas, priority
        self._mgr_cls = DistributedConcurrencyManager
        await self.start_consumers()

    async def start_consumers(self) -> None:
        """Called after the first publish, so the lane streams exist; the consumer adds lanes opened later by itself."""
        assert self.world is not None
        for i in range(self._replicas):
            mgr = self._mgr_cls(LOG, RedisConfig(host=self.host, port=self.port), key_prefix=self.prefix)
            await mgr.initialize()
            self.managers.append(mgr)
            mgr = Lossy(mgr, self.revoked)
            c = self._make(
                LOG, self._config(self._lane_topics(self.topic, MessageBrokerType.REDIS), f"recev-{self.sfx}-{i}"),
                retry_manager=self.retry, producer=self.producer, concurrency_manager=None if NO_LEASE else mgr, fair_scheduler_config=fair(),
            )
            self.consumers.append(c)
            await c.start(self.world.message_handler())
        if self._priority:
            from app.services.messaging.consumer_concurrency import PriorityLane
            from tests.unit.services.messaging.governor_test_helpers import (
                make_test_governor,
            )

            mgr = self._mgr_cls(LOG, RedisConfig(host=self.host, port=self.port), key_prefix=self.prefix)
            await mgr.initialize()
            self.managers.append(mgr)
            mgr = Lossy(mgr, self.revoked)
            c = self._make(
                LOG, self._config([self.priority_topic], f"recev-{self.sfx}-p"), retry_manager=self.retry, producer=self.producer, concurrency_manager=None if NO_LEASE else mgr,
                governor=make_test_governor(logger_name="recev"), priority_lane=PriorityLane(heavy_limit=2, light_limit=4, workers=1),
                fair_scheduler_config=fair(),
            )
            self.consumers.append(c)
            await c.start(self.world.message_handler())

    async def publish(self, event_type: str, payload: dict[str, Any], *, priority: bool = False) -> None:
        await self.producer.send_event(self.priority_topic if priority else self.topic, event_type, payload, key=payload.get("recordId"))

    async def streams(self) -> list[str]:
        return [k async for k in self.client.scan_iter("record-events*") if await self.client.type(k) == "stream"]

    async def drained(self) -> bool:
        for s in await self.streams():
            for g in await self.client.xinfo_groups(s):
                if g["name"] != self.group:
                    continue
                if int(g["pending"]) or g["last-delivered-id"] != (await self.client.xinfo_stream(s))["last-generated-id"]:
                    return False
            info = await self.client.xinfo_stream(s)
            if not [g for g in await self.client.xinfo_groups(s) if g["name"] == self.group] and info["length"]:
                return False
        return True

    drained_or_dead = drained

    async def stop(self) -> None:
        for c in self.consumers:
            try:
                await c.stop()
            except Exception:
                LOG.exception("stop")
        for m in self.managers:
            with contextlib.suppress(Exception):
                await m.cleanup()
        with contextlib.suppress(Exception):
            await self.producer.cleanup()
        # database 13 belongs to these tests: remove the keys they made, one by one (never FLUSHDB)
        keys = [k async for k in self.client.scan_iter("*")]
        for k in keys:
            await self.client.delete(k)
        db0 = type(self.client)(host=self.host, port=self.port, db=0)
        for k in [k async for k in db0.scan_iter(f"{self.prefix}*")]:
            await db0.delete(k)
        await db0.aclose()
        await self.client.aclose()


class KafkaRig(_RedisLeaseStealer, Rig):
    kind = "kafka"
    PARTS = 4

    def __init__(self, sfx: str, monkeypatch: Any) -> None:  # noqa: ANN401
        self._lease_env(monkeypatch)
        self.bootstrap = os.environ["KAFKA_IT_BOOTSTRAP"]
        self.sfx = sfx
        self.prefix = f"recev:{sfx}"
        self.topic, self.priority_topic = f"recev-rec-{sfx}", f"recev-prio-{sfx}"
        self.group = f"recev-idx-{sfx}"
        self.consumers: list[Any] = []
        self.managers: list[Any] = []

    async def start(self, world: World, replicas: int = 1, *, priority: bool = True) -> None:
        from app.services.messaging.distributed_concurrency import (
            DistributedConcurrencyManager,
        )
        from app.services.messaging.kafka.config.kafka_config import (
            KafkaConsumerConfig,
            KafkaProducerConfig,
        )
        from app.services.messaging.kafka.consumer.indexing_consumer import (
            IndexingKafkaConsumer,
        )
        from app.services.messaging.kafka.producer.producer import (
            KafkaMessagingProducer,
        )
        from app.services.messaging.lanes.hash_router import KafkaLaneRouter
        from app.services.messaging.lanes.interface import LaneConfig
        from app.services.messaging.lanes.producer import LaneAwareProducer
        from tests.integration.messaging.conftest import create_kafka_topic

        await create_kafka_topic(self.bootstrap, self.topic, self.PARTS)
        if priority:
            await create_kafka_topic(self.bootstrap, self.priority_topic, 1)
        self.producer = LaneAwareProducer(
            LOG, KafkaMessagingProducer(LOG, KafkaProducerConfig(bootstrap_servers=[self.bootstrap], client_id=f"recev-{self.sfx}-prod")),
            KafkaLaneRouter(self.PARTS), LaneConfig(lane_count=self.PARTS, laned_topics=(self.topic,)),
        )
        await self.producer.initialize()
        self.plain = None
        if priority:
            self.plain = KafkaMessagingProducer(LOG, KafkaProducerConfig(bootstrap_servers=[self.bootstrap], client_id=f"recev-{self.sfx}-prodp"))
            await self.plain.initialize()
        from redis.asyncio import Redis

        from app.services.messaging.retry_manager import RetryManager

        url = os.environ["REDIS_RUNTIME_TEST_URL"]
        host, port = url.rsplit(":", 1)
        self._redis = Redis(host=host, port=int(port), db=RDB)
        retry = RetryManager(LOG, redis_config=RedisConfig(host=host, port=int(port), db=RDB))
        await retry.initialize()
        for i in range(replicas):
            mgr = DistributedConcurrencyManager(LOG, RedisConfig(host=host, port=int(port)), key_prefix=f"recev:{self.sfx}")
            await mgr.initialize()
            self.managers.append(mgr)
            mgr = Lossy(mgr, self.revoked)
            c = IndexingKafkaConsumer(
                LOG, KafkaConsumerConfig(topics=[self.topic], client_id=f"recev-{self.sfx}-{i}", group_id=self.group, auto_offset_reset="earliest",
                                         enable_auto_commit=False, bootstrap_servers=[self.bootstrap]),
                retry_manager=retry, producer=self.producer, concurrency_manager=None if NO_LEASE else mgr, fair_scheduler_config=fair(),
            )
            self.consumers.append(c)
            await c.start(world.message_handler())
        if priority:
            from app.services.messaging.consumer_concurrency import PriorityLane
            from tests.unit.services.messaging.governor_test_helpers import (
                make_test_governor,
            )

            mgr = DistributedConcurrencyManager(LOG, RedisConfig(host=host, port=int(port)), key_prefix=f"recev:{self.sfx}")
            await mgr.initialize()
            self.managers.append(mgr)
            mgr = Lossy(mgr, self.revoked)
            c = IndexingKafkaConsumer(
                LOG, KafkaConsumerConfig(topics=[self.priority_topic], client_id=f"recev-{self.sfx}-p", group_id=self.group + "-p",
                                         auto_offset_reset="earliest", enable_auto_commit=False, bootstrap_servers=[self.bootstrap]),
                retry_manager=retry, producer=self.plain or self.producer, concurrency_manager=None if NO_LEASE else mgr, governor=make_test_governor(logger_name="recev"),
                priority_lane=PriorityLane(heavy_limit=2, light_limit=4, workers=1), fair_scheduler_config=fair(),
            )
            self.consumers.append(c)
            await c.start(world.message_handler())

    async def publish(self, event_type: str, payload: dict[str, Any], *, priority: bool = False) -> None:
        if priority or event_type in CLEANUP_EVENT_TYPES:
            await self.plain.send_event(topic=self.priority_topic, event_type=event_type, payload=payload, key=payload.get("recordId"))
        else:
            await self.producer.send_event(self.topic, event_type, payload, key=payload.get("recordId"))

    async def drained(self) -> bool:
        from aiokafka import AIOKafkaConsumer, TopicPartition

        from tests.integration.messaging.conftest import committed_offsets

        if getattr(self, "_probe", None) is None:
            self._probe = AIOKafkaConsumer(bootstrap_servers=self.bootstrap)
            await self._probe.start()
        for topic, group, parts in ((self.topic, self.group, self.PARTS), (self.priority_topic, self.group + "-p", 1)):
            ends = await self._probe.end_offsets([TopicPartition(topic, p) for p in range(parts)])
            committed = await committed_offsets(self.bootstrap, group, topic)
            for tp, end in ends.items():
                if end and committed.get(tp.partition, 0) < end:
                    return False
        return True

    drained_or_dead = drained

    async def stop(self) -> None:
        from tests.integration.messaging.conftest import delete_kafka_topic

        if getattr(self, "_probe", None) is not None:
            with contextlib.suppress(BaseException):
                await self._probe.stop()
        for c in self.consumers:
            try:
                await c.stop()
            except Exception:
                LOG.exception("stop")
        for m in self.managers:
            with contextlib.suppress(Exception):
                await m.cleanup()
        for p in (getattr(self, "producer", None), getattr(self, "plain", None)):
            if p is not None:
                with contextlib.suppress(Exception):
                    await p.cleanup()
        from redis.asyncio import Redis

        url = os.environ["REDIS_RUNTIME_TEST_URL"]
        host, port = url.rsplit(":", 1)
        db0 = Redis(host=host, port=int(port), db=0)
        for k in [k async for k in db0.scan_iter(f"recev:{self.sfx}*")]:
            await db0.delete(k)
        await db0.aclose()
        for k in [k async for k in self._redis.scan_iter("*")]:  # database 13 holds only these tests' retry counters
            await self._redis.delete(k)
        await self._redis.aclose()
        await delete_kafka_topic(self.bootstrap, self.topic)
        await delete_kafka_topic(self.bootstrap, self.priority_topic)
