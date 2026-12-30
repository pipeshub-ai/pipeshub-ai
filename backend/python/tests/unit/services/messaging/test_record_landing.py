"""A record that is admitted through the real indexing consumer lands its index permit when it sends its first embedding batch.

Without the landing the first growth of an adaptive pool waits for every warm-start record to finish, not merely to land.
"""
from __future__ import annotations

import asyncio
import json
import logging
from concurrent.futures import Future
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.messaging.kafka.consumer.indexing_consumer import (
    IndexingKafkaConsumer,
)
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.resource_governor.controller import ResourceGovernor
from app.services.resource_governor.feedback import DownstreamFeedback
from app.services.resource_governor.models import Pool, ResourceSnapshot
from app.services.resource_governor.record_wiring import RecordSources
from app.services.resource_governor.signals import RecordLeadMeter, VectorWriteStats
from app.utils import indexing_timing

from ..resource_governor.test_record_concurrency_wiring import FakeKeys
from .test_indexing_consumer import _make_message, plain_config  # noqa: F401
from .test_redis_streams_indexing_consumer import (  # noqa: F401
    _submit_without_running,
    _valid_fields,
    config,
)


class _Probe:
    def snapshot(self) -> ResourceSnapshot:
        return ResourceSnapshot(
            cpu_quota=4.0, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0,
            mem_limit_bytes=8 << 30, mem_working_set_bytes=1 << 30, source="test",
        )


def _governor() -> ResourceGovernor:
    sources = RecordSources(keys=FakeKeys(), lead=RecordLeadMeter(), writes=VectorWriteStats(), feedback=DownstreamFeedback())
    return ResourceGovernor(logger=logging.getLogger("landing"), probe=_Probe(), record_sources=sources)


def _handler(governor: ResourceGovernor, seen: dict[str, int]):  # noqa: ANN202
    """A handler that, once admitted, reads the index gate's warm-start count, sends its first batch, and reads it again."""

    async def handler(_msg):  # noqa: ANN202
        gate = governor.gate(next(p for p in (Pool.INDEX_HEAVY, Pool.INDEX_LIGHT) if governor.gate(p).in_use))
        seen["before"] = gate.snapshot().warm_unlanded
        indexing_timing.note_embed_started()
        seen["after"] = gate.snapshot().warm_unlanded
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

    return handler


@pytest.mark.asyncio
async def test_a_redis_streams_record_lands_its_permit_at_its_first_embedding_batch(config) -> None:  # noqa: F811
    governor = _governor()
    consumer = IndexingRedisStreamsConsumer(logging.getLogger("landing"), config, retry_manager=None, producer=None, governor=governor)
    consumer._pending_message_is_owned = AsyncMock(return_value=True)
    consumer.parsing_semaphore = asyncio.Semaphore(1)
    consumer.indexing_semaphore = asyncio.Semaphore(1)
    seen: dict[str, int] = {}
    consumer.message_handler = _handler(governor, seen)
    consumer.redis = AsyncMock()
    loop = MagicMock()
    loop.is_running.return_value = True
    consumer.main_loop = loop
    ack: Future = Future()
    ack.set_result(1)
    with patch("asyncio.run_coroutine_threadsafe", side_effect=_submit_without_running(ack)):
        await consumer._process_message_wrapper("stream-a", "1-0", _valid_fields(payload={"recordId": "r1"}))
    governor.close()
    assert seen == {"before": 1, "after": 0}


@pytest.mark.asyncio
async def test_a_kafka_record_lands_its_permit_at_its_first_embedding_batch(plain_config) -> None:  # noqa: F811
    governor = _governor()
    consumer = IndexingKafkaConsumer(logging.getLogger("landing"), plain_config, governor=governor)
    consumer.parsing_semaphore = asyncio.Semaphore(1)
    consumer.indexing_semaphore = asyncio.Semaphore(1)
    seen: dict[str, int] = {}
    consumer.message_handler = _handler(governor, seen)
    message = _make_message(value=json.dumps({"eventType": "test", "payload": {"recordId": "r1"}}).encode("utf-8"))
    await consumer._IndexingKafkaConsumer__process_message_wrapper(message)
    governor.close()
    assert seen == {"before": 1, "after": 0}
