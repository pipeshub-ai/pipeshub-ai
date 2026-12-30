"""What the indexing consumers and the PostgreSQL queue announce: ``indexing.stage.completed`` per stage of a
record's delivery, ``message.consumed`` for the delivery itself and ``message.published`` from the queue's producer."""

import asyncio
import contextlib
import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import org_context
from app.core.db.errors import CommitOutcomeUnknown
from app.platform_events import catalog
from app.services.messaging import broker_events
from app.services.messaging import consumer_concurrency as concurrency
from app.services.messaging.config import RedisStreamsConfig
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.postgres.producer import PgMessagingProducer
from app.services.messaging.postgres.queue import Delivery
from app.utils import indexing_timing as timing
from app.utils.api_call import ApiCallError
from tests.support.platform_event_capture import captured_events, facts
from tests.unit.services.messaging.test_indexing_end import (
    _Exhausted,
    _handler,
    _pg,
    _PgQueue,
    _run,
    _Tracker,
)
from tests.unit.services.messaging.test_indexing_message_binding import (
    LOGGER,
    _kafka,
    _redis,
    _value,
)

SECRET = "SEEDED-payload-text"
STAGE_FIELDS = set(catalog.EVENTS["indexing.stage.completed"].fields)
BROKERS = pytest.mark.parametrize("broker", ["redis", "kafka"])


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker_events, "_types", set())
    monkeypatch.setattr(timing, "_connectors", set())
    monkeypatch.setenv("MAX_DELIVERY_ATTEMPTS", "3")


class TestStages:
    def _timeline(self, **begin: object) -> tuple[timing.RecordTimeline, object]:
        return timing.begin_record("rec-1", "newRecord", "light", **{"started": time.perf_counter() - 10, **begin})

    def test_each_stage_a_record_spent_time_in_is_announced_when_it_ends(self) -> None:
        with captured_events("indexing.stage.completed") as events, org_context.for_org("org_a", job="test"):
            now = time.perf_counter()  # one clock reading for the start and the marks: the durations below are exact
            timeline, token = self._timeline(started=now - 10, connector="DRIVE")
            timeline.mark(timing.ADMITTED, now - 8)
            timeline.mark(timing.PARSE_REQUESTED, now - 7)
            timeline.mark(timing.PARSE_ADMITTED, now - 6)
            timeline.mark(timing.PARSED, now - 4)
            for step, seconds in (("download", 0.5), ("extract", 1.0), ("entities.extract", 0.25), ("embed.sparse", 0.5),
                                  ("vector.upsert", 0.75), ("vector.upsert", 0.25), ("entities.persist", 0.5), ("lease.record", 0.125)):
                timing.record_stage(step, seconds)
            timing.end_record(timeline, token, outcome="ok")

        stages = facts(events, "indexing.stage.completed")
        assert all(set(stage) == STAGE_FIELDS for stage in stages)
        assert [(s["stage"], round(s["duration_seconds"], 3), s["count"], s["outcome"]) for s in stages] == [
            ("queued", 3.0, 1, "success"),  # 2 s for an indexing slot, 1 s for a parse slot
            ("fetch", 0.5, 1, "success"),
            ("parse", 2.0, 1, "success"),
            ("extract", 1.25, 2, "success"),
            ("embed", 0.5, 1, "success"),
            ("store", 1.5, 3, "success"),
            ("other", 0.125, 1, "success"),
        ]
        assert {(s["connector"], s["org_id"], s["record_id"]) for s in stages} == {("DRIVE", "org_a", "rec-1")}

    def test_a_step_that_raised_fails_its_stage_only(self) -> None:
        with captured_events("indexing.stage.completed") as events:
            timeline, token = self._timeline()
            timeline.mark(timing.ADMITTED)
            with timing.stage("embed.sparse"):
                pass
            with pytest.raises(RuntimeError), timing.stage("vector.upsert"):
                raise RuntimeError(SECRET)
            timing.end_record(timeline, token, outcome="failed")

        outcomes = {s["stage"]: s["outcome"] for s in facts(events, "indexing.stage.completed")}
        assert outcomes == {"queued": "success", "embed": "success", "store": "failure"}
        assert SECRET not in repr(events)

    @pytest.mark.parametrize(
        ("errors", "expected"),
        [
            ([ApiCallError(SECRET, status_code=404)], "not_found"),
            ([ConnectionError(SECRET)], "unavailable"),
            ([RuntimeError(SECRET)], "internal"),
            ([asyncio.CancelledError()], "cancelled"),
            # The signed URL was refused, then the connector's own route failed: the second is why there is no file.
            ([ApiCallError(SECRET, status_code=403), ApiCallError(SECRET, status_code=404)], "not_found"),
            # A step cancelled because the one beside it failed does not hide that failure.
            ([ConnectionError(SECRET), asyncio.CancelledError()], "unavailable"),
            ([asyncio.CancelledError(), ConnectionError(SECRET)], "unavailable"),
        ],
        ids=["404", "outage", "bug", "cancelled", "fallback failed too", "cancelled after", "cancelled before"],
    )
    def test_a_failed_stage_says_why_by_class_only(self, errors: list[BaseException], expected: str) -> None:
        with captured_events("indexing.stage.completed") as events:
            timeline, token = self._timeline()
            timeline.mark(timing.ADMITTED)
            for error in errors:
                with pytest.raises(type(error)), timing.stage("download"):
                    raise error
            timing.end_record(timeline, token, outcome="failed")

        assert {s["stage"]: s["error_class"] for s in facts(events, "indexing.stage.completed")} == {
            "queued": None, "fetch": expected,
        }
        assert SECRET not in repr(events)

    def test_a_parse_that_did_not_return_has_the_class_of_the_records_own_failure(self) -> None:
        with captured_events("indexing.stage.completed") as events:
            timeline, token = self._timeline()
            for mark in (timing.ADMITTED, timing.PARSE_REQUESTED, timing.PARSE_ADMITTED):
                timeline.mark(mark)
            timing.note(exc=TimeoutError())
            timing.end_record(timeline, token, outcome="failed")

        assert [(s["stage"], s["error_class"]) for s in facts(events, "indexing.stage.completed")] == [
            ("queued", None), ("parse", "timeout"),
        ]

    def test_a_record_that_never_got_a_slot_or_never_finished_parsing_says_so(self) -> None:
        with captured_events("indexing.stage.completed") as events:
            timeline, token = self._timeline()
            timing.end_record(timeline, token, outcome="stopped")
            timeline, token = self._timeline()
            timeline.mark(timing.ADMITTED)
            timeline.mark(timing.PARSE_REQUESTED)
            timeline.mark(timing.PARSE_ADMITTED)
            timing.end_record(timeline, token, outcome="failed")

        assert [(s["stage"], s["outcome"]) for s in facts(events, "indexing.stage.completed")] == [
            ("queued", "failure"), ("queued", "success"), ("parse", "failure"),
        ]

    @pytest.mark.parametrize(
        ("step", "stage"),
        [("download", "fetch"), ("chunk", "extract"), ("images.describe", "extract"), ("entities.resolve", "extract"),
         ("entities.upsert", "store"), ("embed.image", "embed"), ("blob.write", "store"), ("graph.enrich", "store"),
         ("swap.finish", "store"), ("reconcile", "store"), ("seeds", "other"), ("a.step.added.later", "other")],
    )
    def test_every_step_belongs_to_one_of_a_closed_set_of_stages(self, step: str, stage: str) -> None:
        assert timing.stage_of(step) == stage and stage in timing.STAGES

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("DRIVE", "DRIVE"), ("SHAREPOINT ONLINE", "SHAREPOINT ONLINE"), (None, "unknown"), ("", "unknown"), (7, "unknown"),
         ("x" * 65, "unknown"), ("a@b.co", "unknown")],
    )
    def test_a_connector_type_is_a_short_name_or_unknown(self, value: object, expected: str) -> None:
        assert timing.connector_type(value) == expected

    def test_distinct_connector_types_are_capped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(timing, "_MAX_CONNECTORS", 1)

        assert [timing.connector_type(v) for v in ("A", "B", "A")] == ["A", "unknown", "A"]

    def test_nothing_is_built_when_nobody_listens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(timing.RecordTimeline, "stage_facts", lambda *_a: pytest.fail("built facts nobody hears"))
        timeline, token = self._timeline(broker="kafka", topic="record-events")

        timing.end_record(timeline, token, outcome="ok")


class TestIndexingConsumers:
    @BROKERS
    async def test_a_delivery_is_announced_with_its_stages_and_as_consumed(self, broker: str) -> None:
        with captured_events("indexing.stage.completed", "message.consumed") as events:
            assert await _run(broker, _handler()) is True

        (consumed,) = facts(events, "message.consumed")
        assert set(consumed) == set(catalog.EVENTS["message.consumed"].fields)
        assert (consumed["broker"], consumed["topic"], consumed["message_type"], consumed["outcome"]) == (
            broker, "record-events", "newRecord", "success")
        stages = facts(events, "indexing.stage.completed")
        assert stages and stages[0]["stage"] == "queued"
        assert {(s["record_id"], s["org_id"]) for s in stages} == {("rec-1", "org_a")}

    @BROKERS
    async def test_a_failure_that_will_be_retried_is_consumed_as_a_retry(self, broker: str) -> None:
        with captured_events("message.consumed") as events:
            await _run(broker, _handler(ConnectionError("down")), retry_manager=_Tracker())

        assert [c["outcome"] for c in facts(events, "message.consumed")] == ["retry"]

    @BROKERS
    async def test_a_failed_delivery_says_why_without_the_errors_text(self, broker: str) -> None:
        with captured_events("message.consumed") as events:
            await _run(broker, _handler(ConnectionError(SECRET)), retry_manager=_Tracker())
            await _run(broker, _handler(ConnectionError(SECRET)), retry_manager=_Exhausted())
            await _run(broker, _handler())

        assert [(c["outcome"], c["reason"], c["error_class"]) for c in facts(events, "message.consumed")] == [
            ("retry", "exception", "unavailable"), ("dead_letter", "attempts_exhausted", "unavailable"), ("success", None, None),
        ]
        assert SECRET not in repr(events)

    @BROKERS
    @pytest.mark.parametrize("error", [None, ConnectionError("down")], ids=["indexed", "retried"])
    async def test_the_stages_are_announced_before_the_delivery_they_belong_to(self, broker: str, error: Exception | None) -> None:
        with captured_events("indexing.stage.completed", "message.consumed") as events:
            await _run(broker, _handler(error), retry_manager=_Tracker() if error else None)

        *stages, last = [name for name, _payload in events]
        assert last == "message.consumed"
        assert stages and set(stages) == {"indexing.stage.completed"}

    @BROKERS
    async def test_a_hand_back_without_an_attempt_is_requeued_not_a_retry(self, broker: str) -> None:
        with captured_events("message.consumed") as events:
            await _run(broker, _handler(concurrency.RecordLeaseHeld("busy", delay_s=1.0)))

        assert [c["outcome"] for c in facts(events, "message.consumed")] == ["requeued"]

    @BROKERS
    async def test_a_hand_back_the_broker_did_not_take_stays_a_retry(self, broker: str) -> None:
        def setup(c) -> None:
            c._requeue_message = AsyncMock(side_effect=ConnectionError("broker down"))
            if broker == "kafka":
                c._scheduler = object()  # fair scheduling: the message is re-buffered here, not raised
                c._IndexingKafkaConsumer__rebuffer_after_failed_handback = AsyncMock()

        with captured_events("message.consumed") as events:
            await _run(broker, _handler(concurrency.RecordLeaseHeld("busy")), setup=setup)

        assert [c["outcome"] for c in facts(events, "message.consumed")] == ["retry"]

    @BROKERS
    @pytest.mark.parametrize("step", ["count", "publish"])
    async def test_a_hand_back_cancelled_before_the_broker_took_it_stays_a_retry(self, broker: str, step: str) -> None:
        """The handler's own ``except CancelledError`` does not cover a cancellation inside the hand-back."""
        def setup(c) -> None:
            if step == "publish":
                c._requeue_message = AsyncMock(side_effect=asyncio.CancelledError)

        counted = AsyncMock(side_effect=asyncio.CancelledError) if step == "count" else AsyncMock(return_value=(1, False))
        with captured_events("message.consumed") as events, patch.object(concurrency, "record_delivery", counted):
            with pytest.raises(asyncio.CancelledError):
                await _run(broker, _handler(concurrency.RequeueWithoutAttempt("parse slot wait ran out")), setup=setup)

        assert [c["outcome"] for c in facts(events, "message.consumed")] == ["retry"]

    @BROKERS
    async def test_a_hand_back_given_up_at_the_backstop_is_a_dead_letter(self, broker: str) -> None:
        with captured_events("message.consumed") as events, patch.object(
            concurrency, "record_delivery", AsyncMock(return_value=(9, True))
        ):
            await _run(broker, _handler(concurrency.RequeueWithoutAttempt("parse slot wait ran out")))

        assert [c["outcome"] for c in facts(events, "message.consumed")] == ["dead_letter"]

    async def test_redis_lag_is_the_age_of_the_stream_entry(self) -> None:
        c = _redis()
        c.message_handler = _handler()
        entry = f"{int(time.time() * 1000) - 3000}-0"
        with captured_events("message.consumed") as events:
            await c._process_message_wrapper("record-events", entry, {"value": _value()})

        (consumed,) = facts(events, "message.consumed")
        assert 3000 <= consumed["lag_ms"] < 60_000

    @BROKERS
    async def test_a_planned_retry_wait_is_not_lag(self, broker: str) -> None:
        published_ms, due = int(time.time() * 1000) - 900_000, time.time() - 3
        value = _value(payload={"recordId": "rec-1", "orgId": "org_a", "_retry_not_before": due})
        c = _redis() if broker == "redis" else _kafka()
        c.message_handler = _handler()
        with captured_events("message.consumed") as events:
            if broker == "redis":
                await c._process_message_wrapper("record-events", f"{published_ms}-0", {"value": value})
            else:
                message = MagicMock(topic="record-events", partition=0, offset=5, value=value.encode(), timestamp=published_ms)
                await c._IndexingKafkaConsumer__process_message_wrapper(message)

        (consumed,) = facts(events, "message.consumed")
        assert 3000 <= consumed["lag_ms"] < 60_000


class TestPostgresQueue:
    async def _settle(self, consumer: PgMessagingConsumer, value: str, *, topic: str = "record-events") -> list[dict]:
        with captured_events("message.consumed") as events:
            await consumer._settle(Delivery(topic=topic, message_id=7, attempts=1, value=value, key=None))
        return facts(events, "message.consumed")

    async def test_an_indexing_delivery_is_consumed_with_the_lag_its_producer_stamped(self) -> None:
        body = json.loads(_value()) | {"timestamp": int(time.time() * 1000) - 4000, "text": SECRET}

        (consumed,) = await self._settle(_pg(_handler()), json.dumps(body))

        assert set(consumed) == set(catalog.EVENTS["message.consumed"].fields)
        assert (consumed["broker"], consumed["topic"], consumed["message_type"], consumed["outcome"]) == (
            "postgres", "record-events", "newRecord", "success")
        assert 4000 <= consumed["lag_ms"] < 60_000
        assert SECRET not in repr(consumed) and "rec-1" not in repr(consumed)

    @pytest.mark.parametrize(("due_in_s", "at_least"), [(-3, 3000), (600, 0)], ids=["due", "not due yet"])
    async def test_a_planned_retry_wait_is_not_lag(self, due_in_s: int, at_least: int) -> None:
        payload = {"recordId": "rec-1", "orgId": "org_a", "_retry_not_before": time.time() + due_in_s}
        body = json.loads(_value(payload=payload)) | {"timestamp": int(time.time() * 1000) - 900_000}

        (consumed,) = await self._settle(_pg(_handler()), json.dumps(body))

        assert at_least <= consumed["lag_ms"] < 60_000

    async def test_a_failure_with_attempts_left_is_a_retry_and_a_body_that_is_not_json_a_dead_letter(self) -> None:
        (retried,) = await self._settle(_pg(_handler(ConnectionError("down"))), _value())
        (dead,) = await self._settle(_pg(_handler()), "{not json")

        assert (retried["outcome"], retried["lag_ms"]) == ("retry", None)
        assert (dead["outcome"], dead["message_type"]) == ("dead_letter", "unknown")
        assert (retried["reason"], retried["error_class"]) == ("exception", "unavailable")
        assert (dead["reason"], dead["error_class"]) == ("unparseable", None)

    @pytest.mark.parametrize(
        ("handler", "attempts", "expected"),
        [
            (AsyncMock(return_value=True), 1, ("success", None, None)),
            (AsyncMock(return_value=False), 1, ("retry", "handler_false", None)),
            (AsyncMock(side_effect=RuntimeError(SECRET)), 1, ("retry", "exception", "internal")),
            (AsyncMock(side_effect=RuntimeError(SECRET)), 3, ("dead_letter", "attempts_exhausted", "internal")),
        ],
        ids=["handled", "refused", "retried", "given up"],
    )
    async def test_a_delivery_that_is_not_a_records_says_why_it_failed_too(
        self, handler: AsyncMock, attempts: int, expected: tuple
    ) -> None:
        consumer = PgMessagingConsumer(
            logging.getLogger(LOGGER), RedisStreamsConfig(topics=["entity-events"], group_id="g"), queue=_PgQueue()
        )
        consumer.message_handler = handler
        value = json.dumps({"eventType": "userAdded", "payload": {}})
        opened = MagicMock(message={"eventType": "userAdded", "payload": {}}, ctx=None)
        with captured_events("message.consumed") as events, patch(
            "app.services.messaging.postgres.consumer.open_configured", AsyncMock(return_value=opened)
        ):
            await consumer._settle(Delivery(topic="entity-events", message_id=7, attempts=attempts, value=value, key=None))

        (consumed,) = facts(events, "message.consumed")
        assert (consumed["outcome"], consumed["reason"], consumed["error_class"]) == expected
        assert SECRET not in repr(events)

    @pytest.mark.parametrize(
        "handler", [_handler(concurrency.RecordLeaseHeld("busy", delay_s=1.0)), _handler(RuntimeError("bug"))],
        ids=["handed back", "failed"],
    )
    async def test_a_records_delivery_whose_nack_failed_has_the_class_of_the_nack(self, handler: AsyncMock) -> None:
        consumer = _pg(handler)
        consumer.queue.nack.side_effect = ConnectionError("down")
        with captured_events("message.consumed") as events, contextlib.suppress(ConnectionError):
            await consumer._settle(Delivery(topic="record-events", message_id=7, attempts=1, value=_value(), key=None))

        (consumed,) = facts(events, "message.consumed")
        assert (consumed["outcome"], consumed["reason"], consumed["error_class"]) == ("retry", "nack_failed", "unavailable")

    @pytest.mark.parametrize(
        ("handler", "queue_calls", "expected"),
        [
            (AsyncMock(return_value=False), {"nack": ConnectionError(SECRET)}, ("retry", "nack_failed", "unavailable")),
            (AsyncMock(side_effect=RuntimeError(SECRET)), {"nack": ConnectionError(SECRET)}, ("retry", "nack_failed", "unavailable")),
            (AsyncMock(side_effect=concurrency.RequeueWithoutAttempt("wait")), {}, ("requeued", "requeued", None)),
            (AsyncMock(return_value=True), {"admit": [False]}, ("retry", "claim_lost", None)),
            (AsyncMock(return_value=True), {"admit": CommitOutcomeUnknown(SECRET)}, ("retry", "admission_failed", "unavailable")),
        ],
        ids=["nack failed", "nack failed after a failure", "handed back", "claim lost", "admission not recorded"],
    )
    async def test_a_delivery_the_queue_did_not_settle_says_why_too(
        self, monkeypatch: pytest.MonkeyPatch, handler: AsyncMock, queue_calls: dict, expected: tuple
    ) -> None:
        queue = _PgQueue()
        queue.admit = AsyncMock(return_value=True)
        for name, effect in queue_calls.items():
            setattr(queue, name, AsyncMock(side_effect=effect))
        monkeypatch.setattr("app.services.messaging.postgres.consumer.new_admission", AsyncMock(return_value=(1, "mac")))
        consumer = PgMessagingConsumer(
            logging.getLogger(LOGGER), RedisStreamsConfig(topics=["entity-events"], group_id="g"), queue=queue
        )
        consumer.message_handler = handler
        opened = MagicMock(message={"eventType": "userAdded", "payload": {}}, ctx=None)
        value = json.dumps({"eventType": "userAdded", "payload": {}})
        with captured_events("message.consumed") as events, patch(
            "app.services.messaging.postgres.consumer.open_configured", AsyncMock(return_value=opened)
        ), contextlib.suppress(Exception):
            await consumer._settle(Delivery(topic="entity-events", message_id=7, attempts=1, value=value, key=None))

        (consumed,) = facts(events, "message.consumed")
        assert (consumed["outcome"], consumed["reason"], consumed["error_class"]) == expected
        assert SECRET not in repr(events)

    @pytest.mark.parametrize(("still_claimed", "outcome"), [(True, "requeued"), (False, "retry")])
    async def test_a_hand_back_is_requeued_once_the_queue_took_it(self, still_claimed: bool, outcome: str) -> None:
        consumer = _pg(_handler(concurrency.RecordLeaseHeld("busy", delay_s=1.0)))
        consumer.queue.nack.return_value = still_claimed

        (consumed,) = await self._settle(consumer, _value())

        assert consumed["outcome"] == outcome

    @pytest.mark.parametrize(("still_claimed", "outcome"), [(True, "requeued"), (False, "retry")])
    async def test_a_wait_for_the_embedding_precision_is_requeued_too(self, still_claimed: bool, outcome: str) -> None:
        consumer = _pg(_handler())
        consumer.precision_filter = MagicMock(hand_back=MagicMock(return_value={0: 60.0}))
        consumer.queue.nack.return_value = still_claimed

        (consumed,) = await self._settle(consumer, _value())

        assert consumed["outcome"] == outcome

    async def test_a_hand_back_charged_at_the_limit_stays_a_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PG_QUEUE_HANDBACK_LIMIT", "0")

        (consumed,) = await self._settle(_pg(_handler(concurrency.RequeueWithoutAttempt("wait"))), _value())

        assert consumed["outcome"] == "retry"

    async def test_a_delivery_of_another_topic_is_announced_too(self) -> None:
        consumer = PgMessagingConsumer(
            logging.getLogger(LOGGER), RedisStreamsConfig(topics=["entity-events"], group_id="g"), queue=_PgQueue()
        )
        consumer.message_handler = AsyncMock(return_value=True)
        opened = MagicMock(message={"eventType": "userAdded", "payload": {}}, ctx=None)
        with patch("app.services.messaging.postgres.consumer.open_configured", AsyncMock(return_value=opened)):
            (consumed,) = await self._settle(consumer, json.dumps({"eventType": "userAdded", "payload": {}}), topic="entity-events")

        assert (consumed["topic"], consumed["message_type"], consumed["outcome"]) == ("entity-events", "userAdded", "success")

    async def test_a_cancelled_delivery_is_left_to_be_read_again(self) -> None:
        import asyncio

        async def cancelled(_message):  # noqa: ANN202
            raise asyncio.CancelledError
            yield

        with captured_events("message.consumed") as events, pytest.raises(asyncio.CancelledError):
            await _pg(cancelled)._settle(Delivery(topic="record-events", message_id=7, attempts=1, value=_value(), key=None))

        assert [c["outcome"] for c in facts(events, "message.consumed")] == ["retry"]

    async def test_the_body_is_not_read_when_nobody_listens(self) -> None:
        with patch("app.services.messaging.postgres.consumer.broker_events.consumed") as consumed:
            await _pg(_handler())._settle(Delivery(topic="record-events", message_id=7, attempts=1, value=_value(), key=None))

        consumed.assert_not_called()

    async def test_the_producer_announces_each_message_published(self) -> None:
        queue = MagicMock(publish=AsyncMock())
        producer = PgMessagingProducer(logging.getLogger(LOGGER), queue=queue)
        message = {"eventType": "newRecord", "payload": {"text": SECRET}}

        with captured_events("message.published") as events:
            assert await producer.send_message("record-events", message, key="rec-1") is True
            assert await producer.send_messages("record-events", [("k1", dict(message)), ("k2", {"payload": {}})]) == [True, True]

        published = facts(events, "message.published")
        assert all(set(p) == set(catalog.EVENTS["message.published"].fields) for p in published)
        assert [(p["broker"], p["topic"], p["message_type"], p["outcome"]) for p in published] == [
            ("postgres", "record-events", "newRecord", "success"),
            ("postgres", "record-events", "newRecord", "success"),
            ("postgres", "record-events", "unknown", "success"),
        ]
        assert SECRET not in repr(published) and "rec-1" not in repr(published)

    async def test_a_publish_the_queue_refused_is_announced_as_a_failure(self) -> None:
        queue = MagicMock(publish=AsyncMock(side_effect=ConnectionError("down")))
        producer = PgMessagingProducer(logging.getLogger(LOGGER), queue=queue)

        with captured_events("message.published") as events:
            with pytest.raises(ConnectionError):
                await producer.send_message("record-events", {"eventType": "newRecord"})
            assert await producer.send_messages("record-events", [(None, {"eventType": "newRecord"})]) == [False]

        assert [p["outcome"] for p in facts(events, "message.published")] == ["failure", "failure"]
