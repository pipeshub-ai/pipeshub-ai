"""The PostgreSQL indexing consumer runs the record handler on the shared worker loop, like the other brokers' indexing consumers."""

import asyncio
import contextlib
import logging
import threading
from logging import getLogger
from types import SimpleNamespace

import pytest

from app.services.messaging.config import (
    ConsumerType,
    IndexingEvent,
    MessageBrokerType,
    RedisStreamsConfig,
)
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.worker_loop import WorkerLoop

LOG = getLogger("pg-consumer-worker")
CFG = RedisStreamsConfig(topics=["t"], group_id="g")


def _parsed() -> SimpleNamespace:
    return SimpleNamespace(payload={}, org_ctx=None, requestId="r")


async def test_the_handler_runs_on_the_worker_loop_and_the_caller_stays_on_its_own() -> None:
    worker = WorkerLoop(LOG, thread_name="test-indexing-worker")
    try:
        seen: list[str] = []

        async def handler(_msg):  # noqa: ANN202
            seen.append(threading.current_thread().name)
            yield SimpleNamespace(event=IndexingEvent.INDEXING_COMPLETE)

        consumer = PgMessagingConsumer(LOG, CFG, indexing=True, worker=worker)
        consumer.message_handler = handler
        await consumer._drive_indexing(_parsed(), "message:1")

        assert seen == ["test-indexing-worker"]
        assert threading.current_thread().name != "test-indexing-worker"
    finally:
        worker.stop()


async def test_cancelling_the_wait_cancels_the_handler_on_the_worker_loop() -> None:
    worker = WorkerLoop(LOG, thread_name="test-indexing-worker")
    try:
        started = threading.Event()
        cancelled = threading.Event()

        async def handler(_msg):  # noqa: ANN202
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            yield SimpleNamespace(event=IndexingEvent.INDEXING_COMPLETE)

        consumer = PgMessagingConsumer(LOG, CFG, indexing=True, worker=worker)
        consumer.message_handler = handler
        task = asyncio.create_task(consumer._drive_indexing(_parsed(), "message:1"))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(cancelled.wait, 5)
    finally:
        worker.stop()


def test_the_factory_hands_the_worker_to_indexing_consumers_only() -> None:
    worker = WorkerLoop(LOG)
    idx = MessagingFactory.create_consumer(
        LOG, CFG, broker_type=MessageBrokerType.POSTGRES, consumer_type=ConsumerType.INDEXING, worker=worker
    )
    simple = MessagingFactory.create_consumer(LOG, CFG, broker_type=MessageBrokerType.POSTGRES, worker=worker)
    assert idx._worker is worker  # type: ignore[attr-defined]
    assert simple._worker is None  # type: ignore[attr-defined]


async def test_the_handler_logs_under_the_message_request_id_and_org() -> None:
    import json

    from app.services.messaging.postgres.queue import Delivery
    from app.utils.request_context import get_context

    seen: list[tuple[str, str | None]] = []

    async def handler(_msg) -> bool:
        ctx = get_context()
        seen.append((ctx.root_id, ctx.org_id))
        return True

    consumer = PgMessagingConsumer(LOG, CFG)
    consumer.message_handler = handler
    value = json.dumps(
        {"eventType": "e", "payload": {}, "requestId": "req-1", "orgId": "org-1"}
    )
    ok, _, _, _ = await consumer._process(
        Delivery(topic="t", message_id=1, attempts=1, value=value, key=None), final=False
    )

    assert ok
    assert seen == [("req-1", "org-1")]
    assert get_context() is None


async def _process_raising(exc: Exception) -> tuple:
    import json
    from unittest.mock import MagicMock

    from app.services.messaging.postgres.queue import Delivery

    async def handler(_msg) -> bool:
        raise exc

    logger = MagicMock()
    consumer = PgMessagingConsumer(logger, CFG)
    consumer.message_handler = handler
    value = json.dumps({"eventType": "e", "payload": {}, "requestId": "req-1", "orgId": "org-1"})
    result = await consumer._process(
        Delivery(topic="t", message_id=1, attempts=1, value=value, key=None), final=False
    )
    return result, logger


async def test_a_record_deleted_while_indexed_is_not_logged_as_an_error() -> None:
    from app.exceptions.indexing_exceptions import RecordDeletedError

    (ok, terminal, _, _), logger = await _process_raising(RecordDeletedError("rec-1"))

    assert (ok, terminal) == (False, True)
    logger.error.assert_not_called()
    logger.info.assert_called()


async def test_a_record_deleted_while_indexed_is_dead_lettered_without_a_warning() -> None:
    import json
    from unittest.mock import AsyncMock, MagicMock

    from app.exceptions.indexing_exceptions import RecordDeletedError
    from app.services.messaging.postgres.queue import Delivery

    async def handler(_msg) -> bool:
        raise RecordDeletedError("rec-1")

    logger = MagicMock()
    consumer = PgMessagingConsumer(logger, CFG)
    consumer.message_handler = handler
    consumer.queue = MagicMock(dead=AsyncMock(), ack=AsyncMock(), nack=AsyncMock())
    value = json.dumps({"eventType": "e", "payload": {}, "requestId": "req-1", "orgId": "org-1"})

    await consumer._settle(Delivery(topic="t", message_id=1, attempts=1, value=value, key=None))

    consumer.queue.dead.assert_awaited_once()
    logger.warning.assert_not_called()
    logger.error.assert_not_called()


@pytest.mark.parametrize(("final", "level"), [(False, logging.WARNING), (True, logging.ERROR)])
async def test_an_unexpected_failure_is_a_warning_until_its_last_attempt(caplog, final: bool, level: int) -> None:
    import json
    import logging

    from app.services.messaging.postgres.queue import Delivery
    from app.utils.logger import log_record_fields

    async def handler(_msg) -> bool:
        raise RuntimeError("boom")

    consumer = PgMessagingConsumer(LOG, CFG)
    consumer.message_handler = handler
    value = json.dumps({"eventType": "e", "payload": {}, "requestId": "req-1", "orgId": "org-1"})
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        ok, _, _, reason = await consumer._process(
            Delivery(topic="t", message_id=1, attempts=1, value=value, key=None), final=final
        )

    assert not ok
    [line] = [r for r in caplog.records if r.getMessage() == "message.handler_failed"]
    assert line.levelno == level
    assert (line.getMessage(), log_record_fields(line)["error_type"]) == ("message.handler_failed", "RuntimeError")
    assert reason == "internal: RuntimeError"


async def _settle_raising(exc: Exception) -> PgMessagingConsumer:
    """A stage consumer whose handler hands the delivery back with ``exc``."""
    import json
    from unittest.mock import AsyncMock, MagicMock

    from app.services.messaging.postgres.queue import Delivery

    async def handler(_msg) -> bool:
        raise exc

    consumer = PgMessagingConsumer(MagicMock(), CFG)
    consumer.message_handler = handler
    consumer.stage_admission = MagicMock()
    consumer.queue = MagicMock(dead=AsyncMock(), ack=AsyncMock(), nack=AsyncMock())
    value = json.dumps({"eventType": "stageJob", "payload": {}, "requestId": "req-1", "orgId": "org-1"})
    await consumer._settle(Delivery(topic="t", message_id=1, attempts=1, value=value, key=None))
    return consumer


async def test_a_job_held_for_a_connector_delete_waits_alone() -> None:
    """One connector being deleted must not stop the stage for every other connector's jobs."""
    from app.modules.pipeline.worker import StageHeldForDelete

    consumer = await _settle_raising(StageHeldForDelete("connector c1 is being deleted", delay_s=60.0))

    assert consumer._paused_until == 0.0
    (_group, _d, delay, _reason), kwargs = consumer.queue.nack.await_args
    assert delay >= 60.0 and kwargs == {"refund": True}


async def test_a_paused_stage_still_stops_claiming() -> None:
    from app.modules.pipeline.worker import StagePaused

    consumer = await _settle_raising(StagePaused("the model provider is down", delay_s=15.0))

    assert consumer._paused_until > 0.0


@pytest.mark.parametrize(("same_bytes", "repairs_queued"), [(True, 1), (False, 0)])
async def test_a_give_up_queues_one_membership_repair_only_for_a_same_bytes_hand_back(
    monkeypatch: pytest.MonkeyPatch, same_bytes: bool, repairs_queued: int
) -> None:
    """Past the hand-back limit a same-bytes update is abandoned with the reason that names it, so the record handler
    queues its repair; any other counted hand-back keeps the old path (charged as a failure, nothing abandoned here)."""
    import json
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.indexing.connector_off_events import SameBytesSkipPending
    from app.services.messaging.config import StreamMessage
    from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
    from app.services.messaging.postgres.queue import Delivery
    from tests.support.give_up_sink import (
        completed_record_sink,
        repairs,
        update_message_value,
    )

    monkeypatch.setenv("PG_QUEUE_HANDBACK_LIMIT", "1")
    sink = completed_record_sink()
    error = SameBytesSkipPending("r1: skip") if same_bytes else RequeueWithoutAttempt("wait")

    async def handler(_msg) -> bool:
        raise error

    consumer = PgMessagingConsumer(MagicMock(), CFG)
    consumer.message_handler = handler
    consumer.disposition_sink = sink
    consumer.stage_admission = MagicMock()
    consumer._parse_for_sink = AsyncMock(
        return_value=StreamMessage(eventType="updateRecord", payload={"recordId": "r1", "orgId": "org-1"})
    )
    consumer.queue = MagicMock(dead=AsyncMock(), ack=AsyncMock(), nack=AsyncMock())
    delivery = Delivery(topic="t", message_id=1, attempts=1, value=update_message_value().decode(), key=None)
    assert json.loads(delivery.value)["eventType"] == "updateRecord"

    await consumer._settle(delivery)  # the first hand-back: below the limit
    await consumer._settle(delivery)  # the second: past it

    assert len(repairs(sink)) == repairs_queued
    assert consumer.queue.dead.await_count == repairs_queued


@pytest.mark.parametrize("still_claimed", [True, False])
async def test_a_stall_given_up_at_the_backstop_is_dead_lettered_on_its_claim_before_the_record_is_marked(
    monkeypatch: pytest.MonkeyPatch, still_claimed: bool
) -> None:
    """The handler released the record lease when it handed the download back, so a claim that lapsed may have handed
    the row to a consumer now running the record: the dead-letter write is made first, on this claim, and only a
    consumer that still held it tells the sink to mark the record FAILED."""
    import json
    from unittest.mock import AsyncMock, MagicMock

    from app.services.messaging.config import StreamMessage
    from app.services.messaging.download_stall import DownloadStalledRequeue
    from app.services.messaging.postgres.queue import Delivery

    monkeypatch.setenv("PG_QUEUE_HANDBACK_LIMIT", "1")
    order: list[str] = []

    async def handler(_msg) -> bool:
        raise DownloadStalledRequeue("r1: the download from the connector stalled")

    async def dead(*_a, **_k) -> bool:
        order.append("dead")
        return still_claimed

    async def marked(*_a, **_k) -> None:
        order.append("sink")

    consumer = PgMessagingConsumer(MagicMock(), CFG)
    consumer.message_handler = handler
    consumer.disposition_sink = MagicMock(on_message_abandoned=AsyncMock(side_effect=marked))
    consumer._parse_for_sink = AsyncMock(
        return_value=StreamMessage(eventType="newRecord", payload={"recordId": "r1", "orgId": "org-1"})
    )
    consumer.queue = MagicMock(dead=AsyncMock(side_effect=dead), ack=AsyncMock(), nack=AsyncMock())
    value = json.dumps({"eventType": "newRecord", "payload": {"recordId": "r1"}, "requestId": "req-1", "orgId": "org-1"})
    delivery = Delivery(topic="t", message_id=1, attempts=1, value=value, key=None)

    await consumer._settle(delivery)  # the first hand-back: below the limit
    assert order == []
    await consumer._settle(delivery)  # the second: past it

    assert order == (["dead", "sink"] if still_claimed else ["dead"])
    if still_claimed:
        assert consumer.disposition_sink.on_message_abandoned.await_args.kwargs["user_reason"] is not None


@pytest.mark.parametrize("claim_first", [True, False])
@pytest.mark.parametrize("written", [True, False])
async def test_a_delivery_is_settled_as_a_dead_letter_only_once_the_write_is_made(claim_first: bool, written: bool) -> None:
    """message.consumed must not say dead_letter for a write that lost the claim (the row is another consumer's)."""
    import json
    from unittest.mock import AsyncMock, MagicMock

    from app.services.messaging.postgres import consumer as pg
    from app.services.messaging.postgres.queue import Delivery

    consumer = PgMessagingConsumer(MagicMock(), CFG)
    consumer.disposition_sink = None
    consumer.queue = MagicMock(dead=AsyncMock(return_value=written))
    value = json.dumps({"eventType": "newRecord", "payload": {"recordId": "r1"}})
    box = ["unsettled"]
    token = pg._settled.set(box)
    try:
        await consumer._abandon(Delivery(topic="t", message_id=1, attempts=1, value=value, key=None), None, "gave up",
                                claim_first=claim_first)
    finally:
        pg._settled.reset(token)

    assert box == (["dead_letter"] if written else ["unsettled"])


async def test_a_delivery_whose_record_lease_is_not_renewed_is_cancelled_and_redone() -> None:
    """The heartbeat used to ignore the result of renewing: a delivery whose lease lapsed went on writing."""
    from app.services.messaging.postgres.consumer import RecordHeld

    worker = WorkerLoop(LOG, thread_name="test-indexing-worker")
    try:
        started = threading.Event()
        cancelled = threading.Event()

        class Manager:
            renews = True

            async def try_acquire(self, pool: str, owner: str, limit: int, seconds: float) -> bool:
                return True

            async def renew_many(self, leases: list, seconds: float) -> dict:
                return dict.fromkeys(leases, self.renews)

            async def release(self, pool: str, owner: str) -> None:
                return None

        manager = Manager()

        async def handler(_msg):  # noqa: ANN202
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            yield SimpleNamespace(event=IndexingEvent.INDEXING_COMPLETE)

        consumer = PgMessagingConsumer(LOG, CFG, indexing=True, worker=worker, concurrency_manager=manager)  # type: ignore[arg-type]
        consumer.message_handler = handler
        consumer._take_slot = lambda parsed: _none()  # type: ignore[method-assign]
        driver = asyncio.create_task(consumer._drive_indexing(_parsed(), "message:1"))
        await asyncio.to_thread(started.wait, 10)
        await consumer._renew_leases()                    # renewed: the delivery runs on
        assert not driver.done()
        manager.renews = False
        await consumer._renew_leases()                    # not renewed: it is cancelled
        with contextlib.suppress(Exception):
            await driver
        assert driver.done() and isinstance(driver.exception(), RecordHeld)
        assert cancelled.wait(5), "the handler on the worker loop was cancelled"
    finally:
        worker.stop()


async def _none() -> None:
    return None
