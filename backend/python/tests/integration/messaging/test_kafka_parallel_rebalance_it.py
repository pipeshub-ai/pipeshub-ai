"""QA-D: Kafka consumer A stops (rebalance) while one record is still running; consumer B takes over.
Asserts no record is lost and reports how many were run twice, with parallel dispatch on and off.
Needs KAFKA_IT_BOOTSTRAP. Topic/group are unique and the topic is deleted afterwards."""
import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable

import pytest

from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.resource_governor.models import ParseTier
from tests.integration.messaging.conftest import create_kafka_topic, delete_kafka_topic

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(600)]
LOG = logging.getLogger("cutover")
N_PER_PARTITION = 50


def _msg(i: int) -> dict:
    return {"eventType": "newRecord", "timestamp": int(time.time() * 1000),
            "payload": {"recordId": f"r{i}", "orgId": f"cutover-o{i % 3}", "connectorId": f"cutover-c{i % 12}"}}


@pytest.mark.parametrize("parallel", [False, True])
async def test_stop_with_one_slow_record_in_flight(kafka_available, parallel) -> None:
    from app.services.messaging.kafka.config.kafka_config import (
        KafkaConsumerConfig,
        KafkaProducerConfig,
    )
    from app.services.messaging.kafka.consumer.indexing_consumer import (
        IndexingKafkaConsumer,
    )
    from app.services.messaging.kafka.producer.producer import KafkaMessagingProducer
    from app.services.messaging.scheduling.interface import FairSchedulerConfig

    boot = kafka_available
    topic, group = f"cutover-{uuid.uuid4().hex[:8]}", f"cutover-g-{uuid.uuid4().hex[:6]}"
    await create_kafka_topic(boot, topic, 2)
    total = 2 * N_PER_PARTITION
    prod = KafkaMessagingProducer(LOG, KafkaProducerConfig(bootstrap_servers=[boot], client_id="cutover"))
    await prod.initialize()
    await prod.send_messages(topic, [(f"r{i}", _msg(i)) for i in range(total)])
    await prod.cleanup()
    runs: dict[str, list[str]] = {"A": [], "B": []}

    def handler(tag: str, slow_s: float) -> Callable[[object], AsyncIterator[PipelineEvent]]:
        async def handle(m: object) -> AsyncIterator[PipelineEvent]:
            yield PipelineEvent(event=IndexingEvent.START_PARSING, data=PipelineEventData(tier=ParseTier.LIGHT))
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE)
            rid = m.payload["recordId"]  # type: ignore[attr-defined]
            await asyncio.sleep(slow_s if rid == "r0" else 0.01)
            runs[tag].append(rid)
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE)
        return handle

    def consumer(tag: str) -> IndexingKafkaConsumer:
        return IndexingKafkaConsumer(
            LOG, KafkaConsumerConfig(topics=[topic], client_id=f"cutover-{tag}", group_id=group, auto_offset_reset="earliest",
                                     enable_auto_commit=False, bootstrap_servers=[boot]),
            fair_scheduler_config=FairSchedulerConfig(enabled=True, key_fields=("orgId", "connectorId"), default_quantum=1,
                                                      max_buffered_messages=500, max_per_entity_messages=100, max_dwell_seconds=900.0,
                                                      parallel_partitions=parallel))
    try:
        a = consumer("A")
        await a.start(handler("A", 60.0))        # r0 takes 60 s; everything else is quick
        t0 = time.time()
        while time.time() - t0 < 12 and len(runs["A"]) < total - 1:  # noqa: ASYNC110 - polls the consumer's progress until a deadline; then stop A with r0 still running
            await asyncio.sleep(0.2)
        await a.stop()
        b = consumer("B")
        await b.start(handler("B", 0.0))
        t0 = time.time()
        while time.time() - t0 < 60 and len(set(runs["A"]) | set(runs["B"])) < total:  # noqa: ASYNC110 - polls the consumers' progress until a deadline
            await asyncio.sleep(0.5)
        await asyncio.sleep(2)
        await b.stop()
        seen = set(runs["A"]) | set(runs["B"])
        dup = set(runs["A"]) & set(runs["B"])
        print(f"\nKAFKA parallel={parallel} total={total} A_ran={len(runs['A'])} B_ran={len(runs['B'])} run_twice={len(dup)} lost={total - len(seen)}")
        assert len(seen) == total, "records lost"
    finally:
        await delete_kafka_topic(boot, topic)
