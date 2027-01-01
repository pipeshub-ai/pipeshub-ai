"""On every broker an indexing consumer reads nothing until ``work_may_begin`` is set, and stops cleanly before it is."""
from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.messaging.config import RedisStreamsConfig
from app.services.messaging.kafka.config.kafka_config import KafkaConsumerConfig
from app.services.messaging.kafka.consumer import indexing_consumer as kafka_module
from app.services.messaging.kafka.consumer.indexing_consumer import (
    IndexingKafkaConsumer,
)
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.messaging.scheduling.interface import FairSchedulerConfig
from tests.support.eventually import until

LOG = logging.getLogger("work-may-begin-test")
KAFKA = KafkaConsumerConfig(
    topics=["record-events"], client_id="c", group_id="g", auto_offset_reset="earliest", enable_auto_commit=False,
    bootstrap_servers=["localhost:1"],
)
REDIS = RedisStreamsConfig(host="localhost", port=1, topics=["record-events"], client_id="c", group_id="g", block_ms=10)


class Gate(asyncio.Event):
    """``work_may_begin`` that says when somebody waits for it."""

    def __init__(self) -> None:
        super().__init__()
        self.reached = 0

    async def wait(self) -> bool:
        self.reached += 1
        return await super().wait()


async def _nothing_to_read(*_args: object, **_kwargs: object) -> None:
    await asyncio.Event().wait()


def _consumer(broker: str, begin: asyncio.Event | None) -> tuple[Any, AsyncMock]:
    """A consumer that is connected already, and the first read its loop makes."""
    if broker == "postgres":
        queue = MagicMock(ensure_group=AsyncMock(return_value=False), claim=AsyncMock(side_effect=_nothing_to_read))
        consumer: Any = PgMessagingConsumer(LOG, REDIS, indexing=True, queue=queue, work_may_begin=begin)
        return consumer, queue.claim
    if broker == "redis":
        consumer = IndexingRedisStreamsConsumer(LOG, REDIS, fair_scheduler_config=FairSchedulerConfig(enabled=False), work_may_begin=begin)
        consumer.redis = AsyncMock()
        consumer._drain_pending = AsyncMock(side_effect=_nothing_to_read)
        return consumer, consumer._drain_pending
    consumer = IndexingKafkaConsumer(LOG, KAFKA, fair_scheduler_config=FairSchedulerConfig(enabled=False), work_may_begin=begin)
    consumer.consumer = MagicMock(getmany=AsyncMock(side_effect=_nothing_to_read), stop=AsyncMock())
    return consumer, consumer.consumer.getmany


@pytest.mark.parametrize("broker", ["kafka", "redis", "postgres"])
async def test_the_first_read_waits_until_work_may_begin(broker: str) -> None:
    begin = Gate()
    consumer, first_read = _consumer(broker, begin)
    with patch("app.services.messaging.postgres.consumer.listen_dsn", return_value=None):
        await consumer.start(AsyncMock())
        try:
            assert await until(lambda: begin.reached > 0)
            first_read.assert_not_called()
            begin.set()
            assert await until(lambda: first_read.called)
        finally:
            await consumer.stop()


@pytest.mark.parametrize("broker", ["kafka", "redis", "postgres"])
async def test_a_stop_before_work_may_begin_ends_at_once_with_nothing_read(broker: str) -> None:
    begin = Gate()
    consumer, first_read = _consumer(broker, begin)
    with patch("app.services.messaging.postgres.consumer.listen_dsn", return_value=None):
        await consumer.start(AsyncMock())
        assert await until(lambda: begin.reached > 0)
        await asyncio.wait_for(consumer.stop(), 5)
    first_read.assert_not_called()


async def test_a_kafka_join_cut_short_by_a_stop_leaves_the_group() -> None:
    never = Gate()
    client = MagicMock(start=never.wait, stop=AsyncMock())
    consumer = IndexingKafkaConsumer(LOG, KAFKA, fair_scheduler_config=FairSchedulerConfig(enabled=False))
    with patch.object(kafka_module, "AIOKafkaConsumer", return_value=client):
        joining = asyncio.create_task(consumer.start(AsyncMock()))
        assert await until(lambda: never.reached > 0)
        joining.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joining
    client.stop.assert_awaited_once()


async def test_nothing_is_trimmed_before_work_may_begin() -> None:
    """A new group that has read nothing looks unread, so its stream would be cut to the length limit."""
    begin, trimming = Gate(), asyncio.Event()

    async def run_retention(*_args: object, **_kwargs: object) -> None:
        trimming.set()

    consumer, _ = _consumer("redis", begin)
    consumer.config = REDIS.model_copy(update={"retention_mode": "after_ack"})
    lock = MagicMock(release=AsyncMock(), close=AsyncMock())
    with (
        patch("app.services.messaging.redis_streams.indexing_consumer.run_retention_loop", run_retention),
        patch("app.modules.indexing.vector_membership_backfill.VectorMembershipBackfillLeaderLock", return_value=lock),
    ):
        await consumer.start(AsyncMock())
        try:
            assert await until(lambda: begin.reached == 2)  # the read loop and the trimmer
            assert not trimming.is_set()
            begin.set()
            await asyncio.wait_for(trimming.wait(), 5)
        finally:
            await consumer.stop()
