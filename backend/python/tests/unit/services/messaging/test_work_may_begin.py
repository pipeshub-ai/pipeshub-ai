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
    begin = asyncio.Event()
    consumer, first_read = _consumer(broker, begin)
    with patch("app.services.messaging.postgres.consumer.listen_dsn", return_value=None):
        await consumer.start(AsyncMock())
        try:
            await asyncio.sleep(0.05)
            first_read.assert_not_called()
            begin.set()
            assert await until(lambda: first_read.called)
        finally:
            await consumer.stop()


@pytest.mark.parametrize("broker", ["kafka", "redis", "postgres"])
async def test_a_stop_before_work_may_begin_ends_at_once_with_nothing_read(broker: str) -> None:
    consumer, first_read = _consumer(broker, asyncio.Event())
    with patch("app.services.messaging.postgres.consumer.listen_dsn", return_value=None):
        await consumer.start(AsyncMock())
        await asyncio.wait_for(consumer.stop(), 5)
    first_read.assert_not_called()


async def test_a_kafka_join_cut_short_by_a_stop_leaves_the_group() -> None:
    client = MagicMock(start=asyncio.Event().wait, stop=AsyncMock())
    consumer = IndexingKafkaConsumer(LOG, KAFKA, fair_scheduler_config=FairSchedulerConfig(enabled=False))
    with patch.object(kafka_module, "AIOKafkaConsumer", return_value=client):
        joining = asyncio.create_task(consumer.start(AsyncMock()))
        await asyncio.sleep(0.05)
        joining.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joining
    client.stop.assert_awaited_once()
