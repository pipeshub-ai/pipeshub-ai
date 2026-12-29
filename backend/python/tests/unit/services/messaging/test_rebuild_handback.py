"""A rebuild that is handed back every time ends: at the consumer's limit, with a reason, and with a wait before each round."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.messaging.config import StreamMessage, messaging_env
from app.services.messaging.rebuild_handback import RecordSavedMeanwhile


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_kafka_and_redis_give_up_at_the_backstop(kind: str) -> None:
    from tests.support.broker_consumers import (
        body,
        kafka_consumer,
        kafka_record,
        redis_consumer,
    )

    async def handler(_message):  # noqa: ANN202
        raise RecordSavedMeanwhile("r1", changed=False)
        yield  # pragma: no cover

    abandon = AsyncMock()
    if kind == "kafka":
        consumer, _ = kafka_consumer()
        consumer.running = True
        consumer._IndexingKafkaConsumer__abandon_message = abandon  # type: ignore[attr-defined]
    else:
        consumer, _ = redis_consumer()
        consumer._abandon_message = abandon  # type: ignore[method-assign]
    consumer._requeue_message = AsyncMock()  # type: ignore[method-assign]
    consumer.message_handler = handler  # type: ignore[assignment]
    limit = messaging_env.redis_max_deliveries
    manager = AsyncMock()
    manager.unfinished_attempts.return_value = 0
    manager.start_attempt.return_value = 0
    manager.get_retry_count.return_value = 0
    manager.record_delivery.side_effect = range(1, limit + 5)
    consumer.retry_manager = manager

    rounds = 0
    while not abandon.await_count:
        rounds += 1
        assert rounds <= limit + 1, "it goes round for ever"
        if kind == "kafka":
            await consumer._IndexingKafkaConsumer__process_message_wrapper(kafka_record(rounds, body("r1")))  # type: ignore[attr-defined]
        else:
            await consumer._process_message_wrapper("t", f"{rounds}-0", {"value": body("r1")})

    assert abandon.await_args.kwargs["user_reason"] == RecordSavedMeanwhile.give_up_user_reason
    waits = [call.kwargs["delay_s"] for call in consumer._requeue_message.await_args_list]
    assert waits == [10.0] * (rounds - 1)
    assert waits
    manager.increment_and_check.assert_not_awaited()


async def test_postgresql_gives_up_at_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.messaging.postgres.queue import Delivery
    from tests.unit.services.messaging.test_postgres_consumer_worker import (
        CFG,
        PgMessagingConsumer,
    )

    monkeypatch.setenv("PG_QUEUE_HANDBACK_LIMIT", "3")

    async def handler(_message: object) -> bool:
        raise RecordSavedMeanwhile("r1", changed=False)

    consumer = PgMessagingConsumer(MagicMock(), CFG)
    consumer.message_handler = handler
    consumer.disposition_sink = MagicMock(on_message_abandoned=AsyncMock())
    consumer._parse_for_sink = AsyncMock(return_value=StreamMessage(eventType="reindexRecord", payload={"recordId": "r1", "orgId": "org-1"}))
    waits: list[float] = []

    async def nacked(_delivery: Delivery, delay: float, *_args: object, **_kwargs: object) -> bool:
        waits.append(delay)
        return True

    monkeypatch.setattr(consumer, "_nack", nacked)
    consumer.queue = MagicMock(dead=AsyncMock(return_value=True), ack=AsyncMock(), nack=AsyncMock())
    value = json.dumps({"eventType": "reindexRecord", "payload": {"recordId": "r1"}, "requestId": "req-1", "orgId": "org-1"})
    delivery = Delivery(topic="t", message_id=1, attempts=1, value=value, key=None)
    for _ in range(3):
        await consumer._settle(delivery)
    given_up = consumer.disposition_sink.on_message_abandoned
    given_up.assert_not_awaited()
    await consumer._settle(delivery)
    assert given_up.await_args.kwargs["user_reason"] == RecordSavedMeanwhile.give_up_user_reason
    assert len(waits) == 3
    assert min(waits) >= 10
