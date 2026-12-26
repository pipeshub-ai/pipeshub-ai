"""A message that is given up on is kept before it is acknowledged, on Redis Streams and Kafka, in the real consumer loops."""
from __future__ import annotations

import json

import pytest

from app import plugins
from app.exceptions.non_retryable import NonRetryableError
from app.services.messaging import dead_letters
from app.services.messaging.config import StreamMessage
from tests.unit.services.messaging import test_kafka_consumer_delivery as kafka
from tests.unit.services.messaging import test_redis_streams_consumer_delivery as redis
from tests.unit.services.messaging.test_kafka_consumer_delivery import (  # noqa: F401
    _fast_polls,
    broker,
)
from tests.unit.services.messaging.test_redis_streams_consumer_delivery import (  # noqa: F401
    _three_attempts,
    provider,
)

EVENT = {"eventType": "userAdded", "payload": {"orgId": "org-1", "i": 0, "_retry_tracking_id": "x"}}


class Store:
    def __init__(self, failures: int = 0) -> None:
        self.failures, self.letters = failures, {}

    async def keep(self, letter: dead_letters.DeadLetter) -> None:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("store down")
        self.letters[letter.id] = letter


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    store = Store()
    monkeypatch.setitem(plugins._capabilities, dead_letters.DEAD_LETTERS, store)
    return store


async def _refuse(_message: StreamMessage) -> bool:
    raise NonRetryableError("customer text that must not be stored")


async def _run_redis(provider, store: Store) -> None:  # noqa: F811
    await redis._produce(provider, EVENT)
    consumer = await redis._start(provider, _refuse, redis.RetryManager(redis.getLogger("t"), redis_client=provider.get_client()))
    try:
        async def settled() -> bool:
            return bool(store.letters) and await redis._pending(provider) == 0

        await redis._until(settled)
    finally:
        await consumer.stop()


@pytest.mark.parametrize("failures", [0, 2])
async def test_redis_keeps_it_and_never_acknowledges_one_it_could_not_keep(provider, store, failures) -> None:  # noqa: F811
    store.failures = failures
    await _run_redis(provider, store)
    [letter] = store.letters.values()
    assert (letter.org_id, letter.topic, letter.event_type) == ("org-1", redis.TOPIC, "userAdded")
    assert letter.payload == {"orgId": "org-1", "i": 0}
    assert "customer text" not in letter.reason
    assert "NonRetryableError" in letter.reason


@pytest.mark.parametrize("failures", [0, 2])
async def test_kafka_keeps_it_and_never_commits_one_it_could_not_keep(broker, store, failures) -> None:  # noqa: F811
    store.failures = failures
    broker.produce(kafka.TOPIC, EVENT)
    broker.produce(kafka.TOPIC, {"eventType": "userAdded", "payload": {"orgId": "org-2"}})
    consumer = await kafka._start(_refuse, kafka.RetryManager(kafka.logging.getLogger("t"), redis_client=kafka.fakeredis.aioredis.FakeRedis()))
    try:
        await kafka._until(lambda: broker.committed_offset(kafka.GROUP, kafka.TOPIC) == 2)
    finally:
        await consumer.stop()
    assert [letter.org_id for letter in store.letters.values()] == ["org-1", "org-2"]


async def test_a_record_that_failed_to_index_is_not_kept_twice(store) -> None:
    for event_type, kept in (("newRecord", 0), ("deleteRecord", 1)):
        message = StreamMessage(eventType=event_type, payload={"orgId": "org-1", "recordId": "r"})
        await dead_letters.keep_message("record-events", "g", event_type, message, reason="terminal", attempts=1)
        assert len(store.letters) == kept


async def test_nothing_is_kept_without_an_organisation_or_a_plugin(store) -> None:
    await dead_letters.keep_value("t", "g", "1", b"not json", reason="terminal", attempts=1)
    await dead_letters.keep_value("t", "g", "1", '{"eventType": "x", "payload": {}}', reason="terminal", attempts=1)
    assert not store.letters
    plugins._capabilities.pop(dead_letters.DEAD_LETTERS)
    await dead_letters.keep_value("t", "g", "1", '{"eventType": "x", "payload": {"orgId": "o"}}', reason="terminal", attempts=1)
    assert not store.letters


@pytest.mark.parametrize("broker_name", ["redis", "kafka"])
async def test_an_indexing_consumer_keeps_an_event_it_refuses_for_its_age(store, monkeypatch, broker_name) -> None:
    from app.core.envelope import EnvelopeRejected
    from app.services.messaging.kafka.consumer import indexing_consumer as kafka_module
    from app.services.messaging.redis_streams import indexing_consumer as redis_module
    from tests.unit.services.messaging import (
        test_kafka_indexing_poison_offset as on_kafka,
    )
    from tests.unit.services.messaging import (
        test_redis_read_phase_parse_failure as on_redis,
    )

    async def too_old(*_args, **_kwargs) -> None:
        raise EnvelopeRejected("stale")

    event = {"eventType": "deleteRecord", "payload": {"orgId": "org-1", "recordId": "r"}}

    async def parse() -> StreamMessage | None:
        if broker_name == "kafka":
            return await on_kafka._parse(on_kafka._consumer(fair=True), on_kafka._record(event))
        return await on_redis._consumer()._parse_message("1-0", {"value": json.dumps(event)}, on_redis.LANES[0])

    monkeypatch.setattr(kafka_module if broker_name == "kafka" else redis_module, "open_stream_message", too_old)
    store.failures = 1
    with pytest.raises(ConnectionError):  # so the entry is read again, not settled
        await parse()
    assert await parse() is None
    assert [(letter.event_type, letter.reason) for letter in store.letters.values()] == [("deleteRecord", "envelope_rejected")]


async def test_without_a_plugin_redis_acknowledges_a_dropped_message_as_before(provider) -> None:  # noqa: F811
    assert plugins.get_capability(dead_letters.DEAD_LETTERS) is None
    handled = []

    async def refuse(message: StreamMessage) -> bool:
        handled.append(message)
        raise NonRetryableError("no")

    await redis._produce(provider, EVENT)
    consumer = await redis._start(provider, refuse, redis.RetryManager(redis.getLogger("t"), redis_client=provider.get_client()))
    try:
        async def settled() -> bool:
            return bool(handled) and await redis._pending(provider) == 0

        await redis._until(settled)
    finally:
        await consumer.stop()
    assert len(handled) == 1


async def test_without_a_plugin_kafka_commits_a_dropped_message_as_before(broker) -> None:  # noqa: F811
    assert plugins.get_capability(dead_letters.DEAD_LETTERS) is None
    handled = []

    async def refuse(message: StreamMessage) -> bool:
        handled.append(message)
        raise NonRetryableError("no")

    broker.produce(kafka.TOPIC, EVENT)
    consumer = await kafka._start(refuse, kafka.RetryManager(kafka.logging.getLogger("t"), redis_client=kafka.fakeredis.aioredis.FakeRedis()))
    try:
        await kafka._until(lambda: broker.committed_offset(kafka.GROUP, kafka.TOPIC) == 1)
    finally:
        await consumer.stop()
    assert len(handled) == 1


@pytest.mark.parametrize("terminal", [True, False])
async def test_an_indexing_event_neither_kept_nor_sent_again_is_buffered_not_committed(store, terminal) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from tests.unit.services.messaging import (
        test_kafka_indexing_poison_offset as on_kafka,
    )

    consumer = on_kafka._consumer(fair=True)
    consumer.retry_manager = MagicMock(increment_and_check=AsyncMock(return_value=(3, True)), clear=AsyncMock())
    consumer._requeue_message = AsyncMock(side_effect=ConnectionError("broker down"))
    consumer._IndexingKafkaConsumer__rebuffer_after_failed_handback = rebuffer = AsyncMock()
    consumer._IndexingKafkaConsumer__settle_noted = settle = AsyncMock(return_value=True)
    event = {"eventType": "deleteRecord", "payload": {"orgId": "org-1", "recordId": "r"}}

    async def give_up() -> None:
        await consumer._IndexingKafkaConsumer__commit_if_appropriate(
            on_kafka._record(event), StreamMessage(**event), success=False, is_terminal_error=terminal, error_class="SomeError",
        )

    store.failures = 1
    await give_up()
    rebuffer.assert_awaited_once()
    settle.assert_not_awaited()
    assert not store.letters

    await give_up()
    settle.assert_awaited_once()
    [letter] = store.letters.values()
    assert "SomeError" in letter.reason
