"""A record whose measured memory need is above what the installation has ends with a clear reason, on both
brokers' consumers: the sink is told once with the size and the limit, the message is settled, nothing is retried,
and the reservation is given back."""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    RedisStreamsConfig,
)
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.resource_governor.models import ParseTier
from tests.unit.services.messaging.governor_test_helpers import make_test_governor

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

LOGGER = logging.getLogger("test-shaped-refusal")
MIB = 1 << 20
GIB = 1 << 30


def _handler(density: float, parsed: list[str]):  # noqa: ANN202
    async def handler(message) -> AsyncGenerator[PipelineEvent, None]:
        rid = message.payload["recordId"]
        yield PipelineEvent(
            event=IndexingEvent.START_DOWNLOAD, data=PipelineEventData(record_id=rid, size_bytes=190 * MIB, reader="csv")
        )
        yield PipelineEvent(
            event=IndexingEvent.START_PARSING,
            data=PipelineEventData(
                record_id=rid, tier=ParseTier.LIGHT, size_bytes=190 * MIB, reader="csv", spooled=True, density=density
            ),
        )
        parsed.append(rid)  # reached only when admitted
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=rid))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=rid))

    return handler


def _governor():  # noqa: ANN202
    governor = make_test_governor(logger_name="test-shaped-refusal", env_parse=2)
    governor.memory_budget.limit = 8 * GIB
    governor._idle_bytes = 248 * MIB
    return governor


PAYLOAD = {"recordId": "r1", "extension": "csv", "mimeType": "text/csv", "orgId": "o1"}


async def _redis(density: float):  # noqa: ANN202
    consumer = IndexingRedisStreamsConsumer(
        LOGGER, RedisStreamsConfig(host="localhost", port=6379, client_id="c", group_id="g", topics=["t"]),
        retry_manager=None, producer=None, governor=_governor(),
    )
    consumer.running = True
    consumer._pending_message_is_owned = AsyncMock(return_value=True)
    consumer._ack_message = AsyncMock()
    consumer._requeue_message = AsyncMock()
    sink = MagicMock()
    sink.on_message_abandoned = AsyncMock()
    consumer.disposition_sink = sink
    parsed: list[str] = []
    consumer.message_handler = _handler(density, parsed)
    fields = {"value": json.dumps({"eventType": "newRecord", "payload": PAYLOAD})}
    result = await consumer._process_message_wrapper("t", "1-0", fields)
    return consumer, sink, parsed, result


async def test_redis_a_refused_record_ends_with_the_reason_and_is_not_retried() -> None:
    consumer, sink, parsed, result = await _redis(0.0312)
    assert result is False and parsed == []
    sink.on_message_abandoned.assert_awaited_once()
    kwargs = sink.on_message_abandoned.await_args.kwargs
    assert "190 MiB" in kwargs["reason"] and "8.0 GiB" in kwargs["reason"]
    # The record keeps this text, not the generic retries-exhausted one.
    assert kwargs["user_reason"] == kwargs["reason"]
    consumer._ack_message.assert_awaited_once()
    consumer._requeue_message.assert_not_awaited()
    assert consumer.governor.memory_budget.stats()["reserved_bytes"] == 0


async def test_redis_a_record_that_fits_is_parsed() -> None:
    consumer, sink, parsed, result = await _redis(0.0013)
    assert result is True and parsed == ["r1"]
    sink.on_message_abandoned.assert_not_awaited()
    assert consumer.governor.memory_budget.stats()["reserved_bytes"] == 0


async def test_kafka_a_refused_record_ends_with_the_reason_and_is_not_retried() -> None:
    from app.services.messaging.kafka.config.kafka_config import KafkaConsumerConfig
    from app.services.messaging.kafka.consumer.indexing_consumer import (
        IndexingKafkaConsumer,
    )

    cfg = KafkaConsumerConfig(
        topics=["record-events"], client_id="c", group_id="g", auto_offset_reset="earliest", enable_auto_commit=False,
        bootstrap_servers=["broker:9092"],
    )
    consumer = IndexingKafkaConsumer(LOGGER, cfg, governor=_governor())
    consumer.consumer = MagicMock()
    consumer.consumer.commit = AsyncMock()
    consumer.running = True
    sink = MagicMock()
    sink.on_message_abandoned = AsyncMock()
    consumer.disposition_sink = sink
    parsed: list[str] = []
    consumer.message_handler = _handler(0.0312, parsed)
    message = MagicMock()
    message.topic, message.partition, message.offset = "record-events", 0, 3
    message.value = json.dumps({"eventType": "newRecord", "payload": PAYLOAD}).encode()
    result = await consumer._IndexingKafkaConsumer__process_message_wrapper(message)
    assert result is False and parsed == []
    sink.on_message_abandoned.assert_awaited_once()
    kwargs = sink.on_message_abandoned.await_args.kwargs
    assert "190 MiB" in kwargs["reason"]
    assert kwargs["user_reason"] == kwargs["reason"]
    assert consumer.governor.memory_budget.stats()["reserved_bytes"] == 0
