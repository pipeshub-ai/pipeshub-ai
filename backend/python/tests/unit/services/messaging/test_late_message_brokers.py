"""A message that outlived the signature age only by waiting is run on every broker, by the broker's own time.

One rule (``envelope.fresh_when_accepted``), three sources of that time: the id of a Redis stream entry, a Kafka timestamp
the broker set (``LogAppendTime``), and the time a row entered the PostgreSQL queue. ``test_redis_late_record_event.py``
covers the record events on Redis in depth; this file holds the brokers to the same answers, the pipeline's jobs included.
"""
from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.core import envelope
from app.core.org_context import OrgContext
from app.services.messaging import message_log
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    StreamMessage,
)
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.postgres.queue import Delivery
from app.utils import logging_fields
from app.utils.logger import log_record_fields
from app.utils.structured_logging import DefaultLoggingProvider
from tests.support.log_capture import assert_not_logged, logged_line
from tests.unit.services.messaging.test_consumer_inbox import _handler
from tests.unit.services.messaging.test_consumer_inbox import _kafka as _simple_kafka
from tests.unit.services.messaging.test_consumer_inbox import _pg as _simple_postgres
from tests.unit.services.messaging.test_consumer_inbox import _redis as _simple_redis
from tests.unit.services.messaging.test_indexing_message_binding import (
    LOGGER,
    _kafka,
    _redis,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

TOPIC = "record-events"
WAITED = 920  # seconds in the broker: past the 900 s signature age
BROKERS = pytest.mark.parametrize("broker", ["redis", "kafka", "postgres"])
TOLERANT = pytest.mark.parametrize("event_type", ["newRecord", "updateRecord", "reindexRecord", "stageJob", "followerJob"])
CREATE_TIME, LOG_APPEND_TIME = 0, 1


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> bytes:
    """Signed messages are verified and stale ones refused, as a deployment that signs runs."""
    secret = envelope.derive_key("late-message-brokers-secret")

    async def keys() -> tuple[bytes, ...]:
        return (secret,)

    monkeypatch.setattr(envelope, "_keys", keys)
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    monkeypatch.setenv("MAX_DELIVERY_ATTEMPTS", "3")
    monkeypatch.setattr("app.utils.logger.get_provider", lambda: DefaultLoggingProvider())
    monkeypatch.setattr(logging_fields, "_log_once_last", {})
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    return secret


def _signed(key: bytes, event_type: str, signed_ago: float, **extra: object) -> str:
    payload = {"orgId": "org_a", "recordId": "rec-1", "connectorId": "conn-1", "extension": "txt", "mimeType": "text/plain", **extra}
    context = OrgContext("org_a", None, "service", "test", "req-1")
    return json.dumps(envelope.sign(key, TOPIC, payload, context, event_type=event_type, issued_at=int(time.time() - signed_ago)))


def _record(value: str, taken_ago: float, timestamp_type: int = LOG_APPEND_TIME) -> SimpleNamespace:
    return SimpleNamespace(
        topic=TOPIC, partition=0, offset=3, value=value.encode(), key=None,
        timestamp=int((time.time() - taken_ago) * 1000), timestamp_type=timestamp_type,
    )


def _delivery(value: str, taken_ago: float) -> Delivery:
    return Delivery(TOPIC, 7, 1, value, None, accepted_at=time.time() - taken_ago)


def _postgres(precision_filter: object = None) -> PgMessagingConsumer:
    consumer = object.__new__(PgMessagingConsumer)
    consumer.logger = logging.getLogger(LOGGER)
    consumer.indexing = True
    consumer.disposition_sink = None
    consumer.config = SimpleNamespace(group_id="g")
    consumer.queue = SimpleNamespace(admit=AsyncMock(return_value=True), ack=AsyncMock(return_value=True), nack=AsyncMock(return_value=True))
    consumer.precision_filter = precision_filter
    consumer.inbox = consumer.stage_admission = None
    consumer.message_handler = object()
    consumer._paused_until = 0.0
    consumer._handbacks, consumer._handback_log, consumer._opened = {}, {}, {}
    consumer._refunding = set()
    consumer._drive_indexing = AsyncMock()
    consumer._abandon = AsyncMock()
    return consumer


async def _read(broker: str, value: str, taken_ago: float, *, timestamp_type: int = LOG_APPEND_TIME) -> StreamMessage | None:
    """What the broker's indexing consumer makes of a message that entered it ``taken_ago`` seconds ago; None when it is refused."""
    if broker == "redis":
        return await _redis()._parse_message(f"{int((time.time() - taken_ago) * 1000)}-0", {"value": value}, TOPIC)
    if broker == "kafka":
        return await _kafka()._IndexingKafkaConsumer__parse_message(_record(value, taken_ago, timestamp_type))
    consumer = _postgres()
    await consumer._settle(_delivery(value, taken_ago))
    if consumer._drive_indexing.await_count:
        return consumer._drive_indexing.await_args.args[0]
    assert "stale" in consumer._abandon.await_args.args[2]
    return None


@BROKERS
@TOLERANT
async def test_a_message_that_only_waited_is_run(key: bytes, broker: str, event_type: str) -> None:
    message = await _read(broker, _signed(key, event_type, WAITED, signedUrl="https://files.test/v1"), taken_ago=WAITED - 1)

    assert message is not None and message.eventType == event_type
    assert WAITED <= message.late_seconds < WAITED + 60
    assert message.payload["recordId"] == "rec-1" and "signedUrl" not in message.payload


@BROKERS
@TOLERANT
async def test_a_copy_of_an_old_message_written_later_is_refused(key: bytes, broker: str, event_type: str) -> None:
    value = _signed(key, event_type, WAITED)

    assert await _read(broker, value, taken_ago=2) is None  # written just now
    assert await _read(broker, value, taken_ago=WAITED - 902) is None  # a second or two past the age when it entered


@BROKERS
@pytest.mark.parametrize("event_type", ["deleteRecord", "deindexRecord", "purgePaidResults", "syncVectorMembership"])
async def test_an_event_whose_order_matters_keeps_the_plain_age_check(key: bytes, broker: str, event_type: str) -> None:
    assert await _read(broker, _signed(key, event_type, WAITED), taken_ago=WAITED - 1) is None


@BROKERS
async def test_a_message_inside_the_age_is_untouched(key: bytes, broker: str) -> None:
    message = await _read(broker, _signed(key, "updateRecord", 30, signedUrl="https://files.test/v1"), taken_ago=29)

    assert message is not None and message.late_seconds is None
    assert message.payload["signedUrl"] == "https://files.test/v1"


async def test_a_kafka_timestamp_the_producer_set_proves_nothing_and_the_topic_is_named_once(
    key: bytes, caplog: pytest.LogCaptureFixture,
) -> None:
    value = _signed(key, "newRecord", WAITED)
    for _ in range(3):
        assert await _read("kafka", value, taken_ago=WAITED - 1, timestamp_type=CREATE_TIME) is None

    logged_line(caplog.records, logging.WARNING, "message.timestamp.type=LogAppendTime", TOPIC)


async def test_a_truly_stale_kafka_message_does_not_blame_the_topic(key: bytes, caplog: pytest.LogCaptureFixture) -> None:
    assert await _read("kafka", _signed(key, "newRecord", WAITED), taken_ago=2) is None
    assert await _read("kafka", _signed(key, "deleteRecord", WAITED), taken_ago=2, timestamp_type=CREATE_TIME) is None

    assert_not_logged(caplog.records, "LogAppendTime")


async def test_postgres_a_late_message_looked_at_twice_loses_its_url_both_times(key: bytes) -> None:
    """The precision check opens the delivery first and admits it; the handler's own read then finds it admitted, not late."""
    checked: list[StreamMessage] = []
    consumer = _postgres(SimpleNamespace(hand_back=lambda messages: checked.extend(messages) or {}))

    await consumer._settle(_delivery(_signed(key, "updateRecord", WAITED, signedUrl="https://files.test/v1"), WAITED - 1))

    run = consumer._drive_indexing.await_args.args[0]
    for message in (*checked, run):
        assert "signedUrl" not in message.payload and message.late_seconds >= WAITED
    assert len(checked) == 1
    consumer._abandon.assert_not_awaited()


TITLES = "record-title-events"


async def _handled_by_simple_consumer(
    broker: str, key: bytes, event_type: str, *, signed_ago: float, taken_ago: float, timestamp_type: int = LOG_APPEND_TIME,
) -> list[StreamMessage]:
    """What reaches the handler of the broker's simple consumer (the one that reads record titles)."""
    payload = {"orgId": "org_a", "recordId": "rec-1", "eventType": "upsert", "timestamp": 1}
    context = OrgContext("org_a", None, "service", "test", "req-1")
    value = json.dumps(
        envelope.sign(key, TITLES, payload, context, event_type=event_type, issued_at=int(time.time() - signed_ago))
    )
    handler = _handler()
    if broker == "postgres":
        queue = SimpleNamespace(admit=AsyncMock(return_value=True), ack=AsyncMock(return_value=True))
        consumer = _simple_postgres(handler, None, queue)
        consumer._abandon = AsyncMock()
        await consumer._decide(Delivery(TITLES, 7, 1, value, None, accepted_at=time.time() - taken_ago), {})
        return handler.calls
    with message_log.delivery(logging.getLogger(LOGGER), topic=TITLES, message_id="1"):
        if broker == "redis":
            entry = f"{int((time.time() - taken_ago) * 1000)}-0"
            await _simple_redis(handler, None)._process_message_with_classification(TITLES, entry, {"value": value})
        else:
            consumer = _simple_kafka(handler, None)
            consumer.logger = logging.getLogger(LOGGER)
            record = _record(value, taken_ago, timestamp_type)
            record.topic = TITLES
            await consumer._KafkaMessagingConsumer__process_message(record)
    return handler.calls


@BROKERS
async def test_a_record_title_that_only_waited_reaches_its_handler(key: bytes, broker: str) -> None:
    [message] = await _handled_by_simple_consumer(broker, key, "recordTitle", signed_ago=WAITED, taken_ago=WAITED - 1)

    assert message.payload["recordId"] == "rec-1"


@BROKERS
async def test_a_simple_consumer_still_refuses_what_is_truly_stale(key: bytes, broker: str) -> None:
    # A copy written to the broker just now, and an event type whose order matters.
    assert await _handled_by_simple_consumer(broker, key, "recordTitle", signed_ago=WAITED, taken_ago=2) == []
    assert await _handled_by_simple_consumer(broker, key, "orgDeleted", signed_ago=WAITED, taken_ago=WAITED - 1) == []


async def test_the_simple_kafka_consumer_names_a_topic_that_keeps_the_producers_time(
    key: bytes, caplog: pytest.LogCaptureFixture,
) -> None:
    for _ in range(2):
        assert await _handled_by_simple_consumer(
            "kafka", key, "recordTitle", signed_ago=WAITED, taken_ago=WAITED - 1, timestamp_type=CREATE_TIME,
        ) == []

    logged_line(caplog.records, logging.WARNING, "message.timestamp.type=LogAppendTime", TITLES)


async def _finish(message: StreamMessage) -> AsyncGenerator[PipelineEvent, None]:
    for event in (IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE):
        yield PipelineEvent(event=event, data=PipelineEventData(record_id="rec-1"))


@BROKERS
@pytest.mark.parametrize(("signed_ago", "late"), [(WAITED, True), (30, False)])
async def test_the_end_line_says_how_late_the_message_was(
    key: bytes, caplog: pytest.LogCaptureFixture, broker: str, signed_ago: int, late: bool,
) -> None:
    value = _signed(key, "newRecord", signed_ago)
    if broker == "redis":
        consumer = _redis()
        consumer.message_handler = _finish
        entry = f"{int((time.time() - signed_ago + 1) * 1000)}-0"
        assert await consumer._process_message_wrapper(TOPIC, entry, {"value": value}) is True
    elif broker == "kafka":
        consumer = _kafka()
        consumer.message_handler = _finish
        assert await consumer._IndexingKafkaConsumer__process_message_wrapper(_record(value, signed_ago - 1)) is True
    else:
        consumer = _postgres()
        await consumer._settle(_delivery(value, signed_ago - 1))

    end = log_record_fields(logged_line(caplog.records, logging.INFO, "index.end"))
    assert ("late_seconds" in end) is late
    if late:
        assert WAITED <= end["late_seconds"] < WAITED + 60


@pytest.mark.parametrize("broker", ["redis", "kafka"])
class TestARefusedConnectorCleanup:
    """The late-write sweep sends a deleted connector's cleanup again, so a stale one is no lost work; any other refusal is."""

    @pytest.mark.parametrize(("event_type", "level"), [
        ("deleteConnectorEntities", logging.WARNING), ("deleteConnectorEmbeddings", logging.WARNING),
        ("deleteRecord", logging.ERROR), ("deindexRecord", logging.ERROR),
    ])
    async def test_a_stale_one_is_a_warning(
        self, key: bytes, caplog: pytest.LogCaptureFixture, broker: str, event_type: str, level: int,
    ) -> None:
        assert await _read(broker, _signed(key, event_type, WAITED), WAITED - 1) is None

        [line] = [r for r in caplog.records if r.getMessage().startswith("Envelope rejected")]
        assert line.levelno == level and line.filename == "indexing_consumer.py"
        assert f"reason=stale event_type={event_type}" in line.getMessage()
        assert ("sends this cleanup again" in line.getMessage()) is (level == logging.WARNING)

    async def test_one_with_a_bad_signature_is_an_error(self, caplog: pytest.LogCaptureFixture, broker: str) -> None:
        forged = _signed(envelope.derive_key("another secret"), "deleteConnectorEntities", WAITED)

        assert await _read(broker, forged, WAITED - 1) is None

        [line] = [r for r in caplog.records if r.getMessage().startswith("Envelope rejected")]
        assert line.levelno == logging.ERROR and "reason=bad_signature" in line.getMessage()
