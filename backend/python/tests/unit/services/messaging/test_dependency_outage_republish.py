"""The outage's start rides on the message, through the real record handler wrapper and the real re-publish, on every broker.

A hand-back for an outage re-publishes the message with the start of the outage. Any other re-publish (a counted failure: the
dependency answered) drops it, so a later short outage is a new one and is not failed for the time between. PostgreSQL cannot
carry it in the row, so its own hand-back limit bounds the wait.
"""
# ruff: noqa: ANN202, ANN401

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.base_client import ServiceBackpressureError, ServiceUnavailableError
from app.services.docling.client import DoclingNotServing
from app.services.messaging.config import RedisStreamsConfig
from app.services.messaging.kafka.handlers import record as record_module
from app.services.messaging.kafka.utils.utils import KafkaUtils
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.postgres.queue import Delivery
from app.services.messaging.worker_loop import WorkerLoop
from app.services.parsing.client import ParsingClientError
from app.services.parsing.interface import ParseErrorCode
from tests.support.broker_consumers import kafka_consumer, kafka_record, redis_consumer
from tests.support.record_event_harness import Harness, make_payload, make_record

if TYPE_CHECKING:
    from collections.abc import Iterator

T0 = 1_800_000_000_000
HOUR_MS = 3_600_000
FIELD = "dependencyOutageSinceMs"


def _breaker() -> Exception:
    return ServiceUnavailableError("open", status_code=503, service_name="ParsingService", delivered=False)


def _own_failure() -> Exception:
    return ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "model", {"sent": True})


async def _handler(harness: Harness, clock: dict[str, int]) -> Any:
    real = await KafkaUtils.create_record_message_handler(MagicMock(), None, record_event_service=harness.handler)

    async def handler(message: Any):
        with patch.object(record_module, "generate_jwt", AsyncMock(return_value="t")), \
             patch.object(record_module, "make_api_call", AsyncMock(return_value={"data": b"hello"})), \
             patch.object(record_module, "get_epoch_timestamp_in_ms", lambda: clock["ms"]):
            async for event in real(message):
                yield event

    return handler


class _Rig:
    def __init__(self, kind: str, harness: Harness, handler: Any) -> None:
        self.kind, self.sent, self.i = kind, [], 0
        self.charges: list[int] = []
        manager = AsyncMock()
        manager.unfinished_attempts.return_value = 0
        manager.start_attempt.return_value = 0
        manager.get_retry_count.side_effect = lambda *_a, **_k: len(self.charges)

        async def increment(_id: str, limit: int = 3) -> tuple[int, bool]:
            self.charges.append(1)
            return len(self.charges), len(self.charges) >= 3

        manager.increment_and_check.side_effect = increment
        manager.record_delivery.return_value = 1
        producer = MagicMock()

        async def send_event(topic: Any = None, event_type: Any = None, payload: Any = None, **_: Any) -> None:
            self.sent.append(dict(payload))

        producer.send_event = send_event
        if kind == "kafka":
            self.consumer, _ = kafka_consumer()
            self.consumer.running = True
            self.consumer._IndexingKafkaConsumer__abandon_message = AsyncMock()  # type: ignore[attr-defined]
            self.abandon = self.consumer._IndexingKafkaConsumer__abandon_message  # type: ignore[attr-defined]
            self.wrapper = self.consumer._IndexingKafkaConsumer__process_message_wrapper  # type: ignore[attr-defined]
        else:
            self.consumer, _ = redis_consumer()
            del self.consumer._requeue_message  # the helper mocks it: the real one republishes
            self.consumer._abandon_message = AsyncMock()  # type: ignore[method-assign]
            self.abandon = self.consumer._abandon_message
        self.consumer.producer = producer

        async def on_main(coro: Any) -> Any:
            return await coro

        self.consumer._run_on_main_loop = on_main  # type: ignore[method-assign]
        self.consumer.message_handler = handler
        self.consumer.retry_manager = manager
        self.payload = make_payload(parseNow=False)

    async def deliver(self) -> dict[str, Any] | None:
        self.i += 1
        before = len(self.sent)
        raw = json.dumps({"eventType": "reindexRecord", "payload": self.payload})
        if self.kind == "kafka":
            await self.wrapper(kafka_record(self.i, raw))
        else:
            await self.consumer._process_message_wrapper("t", f"{self.i}-0", {"value": raw})
        again = [p for p in self.sent[before:] if p.get("recordId")]
        if again:
            self.payload = {k: v for k, v in again[-1].items() if k != "_retry_not_before"}
            return self.payload
        return None


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "false")  # nothing on the record: the message alone carries the start
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_a_later_blip_after_the_dependency_answered_is_a_new_outage(kind: str) -> None:
    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    rig = _Rig(kind, harness, await _handler(harness, clock))
    harness.fail_with = _breaker()
    first = await rig.deliver()
    assert first is not None and first[FIELD] == T0
    clock["ms"] += 60_000
    harness.fail_with = _breaker()
    second = await rig.deliver()
    assert second is not None and second[FIELD] == T0, "the start is kept across hand-backs of the same outage"
    harness.fail_with = _own_failure()  # the service answered, and the record failed it: counted
    third = await rig.deliver()
    assert third is not None and FIELD not in third and len(rig.charges) == 1
    clock["ms"] += 7 * HOUR_MS
    harness.fail_with = _breaker()
    fourth = await rig.deliver()
    assert rig.abandon.await_count == 0, "a short blip after recovery must not be failed for the hours between"
    assert fourth is not None and fourth[FIELD] == T0 + 7 * HOUR_MS + 60_000


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_a_continuous_outage_past_the_bound_fails_the_record_without_charging_it(kind: str) -> None:
    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    rig = _Rig(kind, harness, await _handler(harness, clock))
    harness.fail_with = _breaker()
    for _ in range(3):
        assert await rig.deliver() is not None
        clock["ms"] += HOUR_MS
    assert rig.charges == []
    clock["ms"] += int(2.9 * HOUR_MS)
    await rig.deliver()
    assert rig.abandon.await_count == 1 and rig.charges == []
    assert any(w.get("indexingStatus") == "FAILED" for w in harness.writes())


@pytest.mark.parametrize("cause", [_breaker, lambda: DoclingNotServing("Docling is not serving")], ids=["breaker", "docling"])
async def test_postgres_bounds_the_wait_by_its_own_hand_back_limit(cause: Any) -> None:
    """The row's value is not rewritten, so the start cannot ride on it: the hand-back limit ends the wait, with a reason."""
    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    harness.fail_with = cause()
    handler = await _handler(harness, clock)
    worker = WorkerLoop(logging.getLogger("outage-pg"), thread_name="outage-pg")
    try:
        consumer = PgMessagingConsumer(
            logging.getLogger("outage-pg"), RedisStreamsConfig(topics=["t"], group_id="g"), indexing=True, worker=worker
        )
        sink = MagicMock(on_message_abandoned=AsyncMock())
        consumer.disposition_sink = sink
        consumer.message_handler = handler
        consumer.queue = MagicMock(dead=AsyncMock(return_value=True), ack=AsyncMock(return_value=True), nack=AsyncMock(return_value=True))
        value = json.dumps({"eventType": "reindexRecord", "payload": make_payload(parseNow=False), "requestId": "r", "orgId": "org-1"})
        for _ in range(400):
            nacks = consumer.queue.nack.await_count
            await consumer._settle(Delivery(topic="t", message_id=1, attempts=1, value=value, key=None))
            if consumer.queue.dead.await_count or consumer.queue.nack.await_count == nacks:
                break
            assert consumer.queue.nack.await_args.kwargs.get("refund") is True, "an outage hand-back was charged"
        assert consumer.queue.dead.await_count == 1
        assert consumer.queue.dead.await_args.args[2].startswith("A service the record needs stayed unavailable")
        assert sink.on_message_abandoned.await_args.kwargs["user_reason"].startswith("A service this file needs")
    finally:
        worker.stop()


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_an_outage_alternating_with_other_hand_backs_still_ends_at_the_bound(kind: str) -> None:
    """An admission wait between two refusals must not restart the outage's clock, or nothing would bound the record."""
    from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout

    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    rig = _Rig(kind, harness, await _handler(harness, clock))
    for i in range(60):
        harness.fail_with = _breaker() if i % 2 == 0 else ParseAdmissionTimeout("parsing", 120.0)
        await rig.deliver()
        clock["ms"] += 20 * 60_000
        if rig.abandon.await_count:
            break
    assert rig.abandon.await_count == 1 and rig.charges == []
    assert (clock["ms"] - T0) <= 7 * HOUR_MS


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_two_blips_hours_apart_never_add_up_through_the_embedding_cut(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A parse that returned ended the outage. The cut that follows is raised by the consumer (its own timeout, after progress):
    its re-publish carries no start, so a second blip hours later is a new outage, not a 6 h one."""
    import asyncio

    from app.modules.indexing.record_progress import current_progress
    from app.services.messaging.config import (
        IndexingEvent,
        MessagingEnvConfig,
        PipelineEvent,
        PipelineEventData,
    )

    monkeypatch.setattr(MessagingEnvConfig, "record_processing_timeout", property(lambda _self: 1.2))
    monkeypatch.setattr(MessagingEnvConfig, "embed_stall_floor_seconds", property(lambda _self: 0.25))
    monkeypatch.setattr(MessagingEnvConfig, "embed_stall_ceiling_seconds", property(lambda _self: 0.25))
    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    rig = _Rig(kind, harness, await _handler(harness, clock))
    harness.fail_with = _breaker()
    first = await rig.deliver()
    assert first is not None and first[FIELD] == T0
    harness.fail_with = None

    async def parsed_then_embedding_hangs(_event_data: Any):
        progress = current_progress()
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
        if progress is not None:
            async def commit(_seconds: float, _uncounted: int) -> bool:
                return True

            progress.bind(record_id="rec-1", delivery_id="d", prior_seconds=0.0, prior_uncounted=0, commit=commit)
            progress.plan(10, 0)
            progress.beat(2)
            progress.beat(2)
        await asyncio.Event().wait()  # the stall: only the consumer's timeout ends it
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

    harness.handler.event_processor.on_event = parsed_then_embedding_hangs
    for _ in range(3):
        clock["ms"] += int(2.9 * HOUR_MS)
        again = await rig.deliver()
        assert again is not None and FIELD not in again, "the start survived a parse that returned"
    harness.handler.event_processor.on_event = harness._on_event
    clock["ms"] += HOUR_MS
    harness.fail_with = _breaker()
    blip = await rig.deliver()
    assert rig.abandon.await_count == 0 and rig.charges == []
    assert blip is not None and blip[FIELD] == clock["ms"], "the second blip is a new outage with its own start"


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_a_hand_back_after_a_parse_neither_counts_nor_clears_the_delivery_count_of_an_outage(kind: str) -> None:
    """The outage hand-back leaves the broker's delivery count alone, so another hand-back's backstop survives the alternation."""
    from app.services.messaging.dependency_outage import DependencyUnavailableRequeue

    assert DependencyUnavailableRequeue("x", delay_s=1.0, since_ms=1, dependency="parsing_service").keeps_delivery_count is True
    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    rig = _Rig(kind, harness, await _handler(harness, clock))
    harness.fail_with = _breaker()
    cleared: list[str] = []
    rig.consumer.retry_manager.clear_deliveries = AsyncMock(side_effect=lambda mid: cleared.append(mid))
    for _ in range(4):
        await rig.deliver()
        clock["ms"] += 60_000
    assert cleared == []


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_an_outage_after_a_parse_keeps_its_own_start_and_still_ends_at_the_bound(kind: str) -> None:
    """The drop happens before the outage's own fields are applied, so an outage raised after PARSING_COMPLETE is not restarted."""
    from app.services.messaging.config import (
        IndexingEvent,
        PipelineEvent,
        PipelineEventData,
    )

    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    rig = _Rig(kind, harness, await _handler(harness, clock))

    async def parsed_then_outage(_event_data: Any):
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
        raise _breaker()

    harness.handler.event_processor.on_event = parsed_then_outage
    starts = set()
    for _ in range(30):
        again = await rig.deliver()
        if again is not None:
            starts.add(again.get(FIELD))
        clock["ms"] += 30 * 60_000
        if rig.abandon.await_count:
            break
    assert starts == {T0}, "one start throughout"
    assert rig.abandon.await_count == 1 and rig.charges == []


def _pod_died() -> Exception:
    """A request that reached the parsing pod and the pod died under it: the record's possible doing, never an outage."""
    return ServiceUnavailableError("reset", service_name="ParsingService", delivered=True)


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_a_flapping_service_with_a_poison_record_still_dead_letters_at_the_budget(kind: str) -> None:
    """Every other delivery finds the breaker open; the deliveries that reach the pod kill it (delivered). The poison is
    charged on each real attempt and dead-letters at 3: no outage hides it."""
    import random

    rng = random.Random(2026121314)
    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    rig = _Rig(kind, harness, await _handler(harness, clock))
    for _ in range(200):
        harness.fail_with = _breaker() if rng.random() < 0.7 else _pod_died()
        await rig.deliver()
        clock["ms"] += rng.randint(2, 20) * 1000
        if rig.abandon.await_count:
            break
    assert rig.abandon.await_count == 1
    assert len(rig.charges) == 3


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_a_dependency_that_flaps_between_refusal_kinds_is_bounded_by_the_wall(kind: str) -> None:
    import random

    from app.services.docling.client import DoclingNotServing

    rng = random.Random(2026121315)
    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    rig = _Rig(kind, harness, await _handler(harness, clock))

    def busy() -> Exception:
        err = ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "busy", {"retry_after": 5.0}, waits_for_service=True)
        err.__cause__ = ServiceBackpressureError("busy", retry_after=5.0, service_name="ParsingService")
        return err

    makers = [_breaker, busy, lambda: DoclingNotServing("docling not serving")]
    for _ in range(500):
        harness.fail_with = rng.choice(makers)()
        await rig.deliver()
        clock["ms"] += rng.randint(5, 40) * 60_000
        if rig.abandon.await_count:
            break
    assert rig.abandon.await_count == 1 and rig.charges == []
    assert clock["ms"] - T0 <= 7 * HOUR_MS


async def test_postgres_keeps_the_hand_back_count_when_the_give_up_cannot_be_settled() -> None:
    """The count is dropped only once the message is settled: a failed settle must not give it 200 more hand-backs."""
    clock = {"ms": T0}
    harness = Harness(make_record(indexingStatus="QUEUED"))
    harness.fail_with = _breaker()
    handler = await _handler(harness, clock)
    worker = WorkerLoop(logging.getLogger("outage-pg-keep"), thread_name="outage-pg-keep")
    try:
        consumer = PgMessagingConsumer(
            logging.getLogger("outage-pg-keep"), RedisStreamsConfig(topics=["t"], group_id="g"), indexing=True, worker=worker
        )
        consumer.message_handler = handler
        consumer.queue = MagicMock(dead=AsyncMock(side_effect=RuntimeError("queue down")), ack=AsyncMock(), nack=AsyncMock(return_value=True))
        value = json.dumps({"eventType": "reindexRecord", "payload": make_payload(parseNow=False), "requestId": "r", "orgId": "org-1"})
        key = ("t", 1)
        raised = False
        for _ in range(260):
            try:
                await consumer._settle(Delivery(topic="t", message_id=1, attempts=1, value=value, key=None))
            except RuntimeError:
                raised = True
                break
        assert raised, "the give-up was reached and its settle failed"
        assert consumer._handbacks.get(key, 0) > 200, "the count survives, so the redelivery is given up on again at once"
    finally:
        worker.stop()
