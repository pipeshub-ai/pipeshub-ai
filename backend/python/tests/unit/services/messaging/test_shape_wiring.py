"""The shape of a record reaches the memory reservation: the handler names the reader at START_DOWNLOAD, and each
indexing consumer reserves the size-only figure for a large spooled-to-be record before its body is fetched."""
from __future__ import annotations

import asyncio
import contextlib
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
from tests.support.eventually import until
from tests.support.settle import settle
from tests.unit.services.messaging.governor_test_helpers import make_test_governor
from tests.unit.services.messaging.spool_support import spool  # noqa: F401
from tests.unit.services.messaging.test_record_spool_lifecycle import build

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.utils import spool as sp

LOGGER = logging.getLogger("test-shape-wiring")
MIB = 1 << 20
GIB = 1 << 30


async def test_the_handler_names_its_reader_at_start_download(spool) -> None:  # noqa: F811
    async def finish(_data: dict, spool_handle: sp.SpoolHandle | None = None) -> AsyncIterator[PipelineEvent]:
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

    handler, payload, _handles, patches = build(spool, finish)
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        seen = [event async for event in handler.process_event("newRecord", payload)]
    start = next(e for e in seen if e.event == IndexingEvent.START_DOWNLOAD)
    assert start.data.reader == "pdf"  # the payload is a pdf: the gate's route


def _governor():  # noqa: ANN202
    governor = make_test_governor(logger_name="test-shape-wiring", env_parse=2)
    governor.memory_budget.limit = 8 * GIB
    return governor


def _handler(started: asyncio.Event, release: asyncio.Event):  # noqa: ANN202
    async def handler(message) -> AsyncIterator[PipelineEvent]:
        rid = message.payload["recordId"]
        yield PipelineEvent(
            event=IndexingEvent.START_DOWNLOAD, data=PipelineEventData(record_id=rid, size_bytes=60 * MIB, reader="csv")
        )
        started.set()
        await release.wait()
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=rid))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=rid))

    return handler


PAYLOAD = {"recordId": "r1", "extension": "csv", "mimeType": "text/csv", "orgId": "o1"}


def _download_estimate(governor) -> dict:
    (info,) = governor.memory_budget.stats().get("estimates", [None])
    return info


async def test_redis_reserves_the_size_only_figure_before_the_download() -> None:
    governor = _governor()
    consumer = IndexingRedisStreamsConsumer(
        LOGGER, RedisStreamsConfig(host="localhost", port=6379, client_id="c", group_id="g", topics=["t"]),
        retry_manager=None, producer=None, governor=governor,
    )
    consumer.running = True
    consumer._pending_message_is_owned = AsyncMock(return_value=True)
    consumer._ack_message = AsyncMock()
    consumer._requeue_message = AsyncMock()
    started, release = asyncio.Event(), asyncio.Event()
    consumer.message_handler = _handler(started, release)
    fields = {"value": json.dumps({"eventType": "newRecord", "payload": PAYLOAD})}
    task = asyncio.ensure_future(consumer._process_message_wrapper("t", "1-0", fields))
    try:
        await settle(started.wait())
        assert await until(lambda: governor.memory_budget.stats()["reserved_bytes"] > 0)
        info = _download_estimate(governor)
        assert (info["reader"], info["basis"], info["sizeBytes"]) == ("csv", "size_only", 60 * MIB)
    finally:
        release.set()
        assert await settle(task) is True


async def test_kafka_reserves_the_size_only_figure_before_the_download() -> None:
    from app.services.messaging.kafka.config.kafka_config import KafkaConsumerConfig
    from app.services.messaging.kafka.consumer.indexing_consumer import (
        IndexingKafkaConsumer,
    )

    governor = _governor()
    cfg = KafkaConsumerConfig(
        topics=["record-events"], client_id="c", group_id="g", auto_offset_reset="earliest", enable_auto_commit=False,
        bootstrap_servers=["broker:9092"],
    )
    consumer = IndexingKafkaConsumer(LOGGER, cfg, governor=governor)
    consumer.consumer = MagicMock()
    consumer.consumer.commit = AsyncMock()
    consumer.running = True
    started, release = asyncio.Event(), asyncio.Event()
    consumer.message_handler = _handler(started, release)
    message = MagicMock()
    message.topic, message.partition, message.offset = "record-events", 0, 3
    message.value = json.dumps({"eventType": "newRecord", "payload": PAYLOAD}).encode()
    task = asyncio.ensure_future(consumer._IndexingKafkaConsumer__process_message_wrapper(message))
    try:
        await settle(started.wait())
        assert await until(lambda: governor.memory_budget.stats()["reserved_bytes"] > 0)
        info = _download_estimate(governor)
        assert (info["reader"], info["basis"], info["sizeBytes"]) == ("csv", "size_only", 60 * MIB)
    finally:
        release.set()
        assert await settle(task) is True
