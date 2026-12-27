"""The same message delivered again and again while the parsing service is unavailable is never charged, never dead-lettered.

Driven through the Kafka and Redis Streams indexing consumers' real per-message wrappers and the real record handler (its
event processor fails as production does while the service is down). A counting retry manager dead-letters on the third
charge, as the default budget does. After the service is back, a failure of the record itself is charged as always.
"""
# ruff: noqa: ANN202, ANN401

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.services.base_client import ServiceUnavailableError
from app.services.messaging.kafka.handlers import record as record_module
from app.services.parsing.client import ParsingClientError
from app.services.parsing.interface import ParseErrorCode
from tests.support.broker_consumers import kafka_consumer, kafka_record, redis_consumer
from tests.support.record_event_harness import Harness, make_payload, make_record

DELIVERIES = 5


def _breaker() -> Exception:
    return ServiceUnavailableError("breaker open", status_code=503, service_name="ParsingService", delivered=False)


def _settings_424() -> Exception:
    return ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "settings", {}, waits_for_service=True)


def _record_failed() -> Exception:
    return ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "model", {"sent": True})


def _manager() -> tuple[AsyncMock, list[int]]:
    charges: list[int] = []
    manager = AsyncMock()
    manager.unfinished_attempts.return_value = 0
    manager.start_attempt.return_value = 0
    manager.get_retry_count.side_effect = lambda *_a, **_k: len(charges)

    async def increment(_id: str, limit: int = 3) -> tuple[int, bool]:
        charges.append(1)
        return len(charges), len(charges) >= 3

    manager.increment_and_check.side_effect = increment
    manager.record_delivery.return_value = 1
    return manager, charges


async def _drive(kind: str, harness: Harness, deliveries: int) -> dict[str, Any]:
    async def handler(message: Any):
        with patch.object(record_module, "generate_jwt", AsyncMock(return_value="t")), \
             patch.object(record_module, "make_api_call", AsyncMock(return_value={"data": b"hello"})):
            async for event in harness.handler.process_event(message.eventType, message.payload):
                yield event

    manager, charges = _manager()
    payload = make_payload(parseNow=False)
    import json

    raw = json.dumps({"eventType": "reindexRecord", "payload": payload})
    if kind == "kafka":
        consumer, _ = kafka_consumer()
        consumer.running = True
        consumer._requeue_message = AsyncMock()  # type: ignore[method-assign]
        consumer._IndexingKafkaConsumer__abandon_message = AsyncMock()  # type: ignore[attr-defined]
        abandon = consumer._IndexingKafkaConsumer__abandon_message  # type: ignore[attr-defined]
        wrapper = consumer._IndexingKafkaConsumer__process_message_wrapper  # type: ignore[attr-defined]
    else:
        consumer, _ = redis_consumer()
        consumer._abandon_message = AsyncMock()  # type: ignore[method-assign]
        abandon = consumer._abandon_message
    consumer.message_handler = handler  # type: ignore[assignment]
    consumer.retry_manager = manager
    for i in range(1, deliveries + 1):
        if consumer._requeue_message.await_args_list:
            # What the broker redelivers: the message as it was re-published, with the fields the hand-back added.
            raw = json.dumps({"eventType": "reindexRecord", "payload": {**payload, **(consumer._requeue_message.await_args.kwargs.get("extra_payload") or {})}})
        if kind == "kafka":
            await wrapper(kafka_record(i, raw))
        else:
            await consumer._process_message_wrapper("t", f"{i}-0", {"value": raw})
        if abandon.await_count:
            break
    carried = [dict(c.kwargs.get("extra_payload") or {}) for c in consumer._requeue_message.await_args_list]
    return {"charges": len(charges), "abandoned": abandon.await_count, "requeues": consumer._requeue_message.await_count, "carried": carried}


@pytest.fixture(autouse=True)
def _fields_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")


@pytest.mark.parametrize("kind", ["kafka", "redis"])
@pytest.mark.parametrize("cause", [_breaker, _settings_424], ids=["breaker_open", "424_backpressure"])
async def test_five_deliveries_during_an_outage_spend_no_attempt(kind: str, cause) -> None:
    harness = Harness(make_record(indexingStatus="QUEUED"))
    harness.fail_with = cause()
    out = await _drive(kind, harness, DELIVERIES)
    assert out["charges"] == 0, f"{kind}: an outage was charged as an attempt"
    assert out["abandoned"] == 0, f"{kind}: dead-lettered during an outage"
    assert out["requeues"] == DELIVERIES


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_a_failure_of_the_record_after_recovery_is_charged_and_dead_letters_at_the_budget(kind: str) -> None:
    harness = Harness(make_record(indexingStatus="QUEUED"))
    harness.fail_with = _breaker()
    during = await _drive(kind, harness, DELIVERIES)
    assert during["charges"] == 0
    harness.fail_with = _record_failed()  # the service is back, and now the record itself fails it
    after = await _drive(kind, harness, 5)
    assert after["charges"] == 3 and after["abandoned"] == 1
