"""A newRecord event that lands on a finished duplicate settles inline under the record lease its own consumer holds.

Observed: the duplicate attach's inline settle asked for ``record:<id>`` through the pipeline's ``RecordLeases`` while the consumer
that runs the event already held it, so the event waited for itself until its 300 s deadline ended in ``RecordBusy``. Each consumer
now marks the lease as held by the event's task (``holding_record_lease``). These tests run the real per-message path of each
broker against a lease store that really refuses a held pool, and the real duplicate check and attach; without the scope the
settle waits for the test's 3 s cap and the event fails.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline import leases as leases_module
from app.modules.pipeline.leases import RecordBusy, RecordLeases
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    RedisStreamsConfig,
)
from app.services.messaging.kafka.config.kafka_config import KafkaConsumerConfig
from app.services.messaging.kafka.consumer.indexing_consumer import (
    IndexingKafkaConsumer,
)
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.messaging.worker_loop import WorkerLoop
from tests.unit.events.test_events import _make_multi_collection_event_processor

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator


LOG = logging.getLogger("record-lease-scope")
SETTLE_CAP_S = 3.0  # what an unscoped settle would wait before RecordBusy: far above the 1 s the scoped one needs


@pytest.fixture
def scope_log(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every consumer's use of the scope, recorded: it is entered once the record lease is held and left when the event ends."""
    log: list[tuple[str, str]] = []
    real = leases_module.holding_record_lease

    @contextlib.contextmanager
    def spy(record_id: str) -> Iterator[None]:
        log.append(("enter", record_id))
        try:
            with real(record_id):
                yield
        finally:
            log.append(("exit", record_id))

    monkeypatch.setattr(leases_module, "holding_record_lease", spy)  # Redis and Kafka enter it through run_holding_record_lease
    monkeypatch.setattr("app.services.messaging.postgres.consumer.holding_record_lease", spy)
    return log


class _LeaseStore:
    """A lease manager that, like the real one, refuses a pool somebody holds."""

    def __init__(self) -> None:
        self.held: dict[str, str] = {}
        self.refused: list[str] = []

    async def try_acquire(self, pool: str, owner: str, limit: int, seconds: float) -> bool:
        if pool in self.held and pool.startswith("record:"):
            self.refused.append(pool)
            return False
        self.held[pool] = owner
        return True

    async def renew(self, pool: str, owner: str, seconds: float) -> bool:
        return self.held.get(pool) == owner

    async def renew_many(self, leases: list, seconds: float) -> dict:
        return dict.fromkeys(leases, True)

    async def release(self, pool: str, owner: str) -> None:
        if self.held.get(pool) == owner:
            del self.held[pool]


class _DuplicateHandler:
    """The record handler's duplicate step: the real ``_check_duplicate_by_md5``, attaching to a finished twin and settling inline."""

    def __init__(self, store: _LeaseStore) -> None:
        self.settled: list[tuple[str, str]] = []
        self.failure: BaseException | None = None
        leases = RecordLeases()
        leases.bind(store)  # type: ignore[arg-type]
        self.ep, gp = _make_multi_collection_event_processor()
        self.ep.processor.sink_orchestrator.blob_storage.get_record_from_storage = AsyncMock(return_value={"md5_hash": "abc"})
        gp.find_duplicate_records.return_value = [{
            "_key": "twin", "connectorName": "GOOGLE_DRIVE", "virtualRecordId": "vr-1", "md5Checksum": "abc",
            "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value,
            "summaryDocumentId": "sum-1",
        }]

        async def still_current() -> bool:
            return True

        async def settle_owed_copy(copy_id: str, stage: str) -> None:
            async with leases.hold(copy_id, owner=f"stage:{stage}", wait_s=SETTLE_CAP_S, still_current=still_current):
                self.settled.append((copy_id, stage))

        self.ep.settle_owed_copy = settle_owed_copy

    async def __call__(self, message: object) -> AsyncGenerator[PipelineEvent, None]:
        record_id = str(message.payload["recordId"])  # type: ignore[attr-defined]
        doc = {"_key": record_id, "orgId": "org-1", "connectorName": "GOOGLE_DRIVE", "md5Checksum": "abc",
               "recordType": "FILE", "sizeInBytes": 10, "classifyOwed": True}
        try:
            decision = await self.ep._check_duplicate_by_md5(b"x", doc)
            assert decision.skip_indexing is True
        except BaseException as exc:
            self.failure = exc
            raise
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))


def _assert_settled_inline(handler: _DuplicateHandler, store: _LeaseStore) -> None:
    assert handler.failure is None, handler.failure
    assert handler.settled == [("r1", "classify")]
    assert store.refused == [], "the settle waited for the lease its own event holds"
    assert not any(pool.startswith("record:") for pool in store.held), "the record lease is released with the event"


async def test_the_redis_consumer_settles_a_duplicate_inline_under_its_own_record_lease(scope_log: list[tuple[str, str]]) -> None:
    store = _LeaseStore()
    handler = _DuplicateHandler(store)
    consumer = IndexingRedisStreamsConsumer(
        LOG, RedisStreamsConfig(host="localhost", port=6379, client_id="c", group_id="g", topics=["t"]),
        retry_manager=None, producer=None, disposition_sink=None,
    )
    consumer.running = True
    consumer.parsing_semaphore = asyncio.Semaphore(4)
    consumer.indexing_semaphore = asyncio.Semaphore(4)
    consumer._pending_message_is_owned = AsyncMock(return_value=True)
    consumer._ack_message = AsyncMock()
    consumer._requeue_message = AsyncMock()
    waiting_while_running: list[bool] = []

    async def watching_handler(message: object) -> AsyncGenerator[PipelineEvent, None]:
        waiting_while_running.append(("t", "1-0") in consumer._dispatched)
        async for event in handler(message):
            yield event

    consumer.message_handler = watching_handler  # type: ignore[assignment]
    consumer.concurrency_manager = store  # type: ignore[assignment]
    consumer._dispatched[("t", "1-0")] = time.time() * 1000.0  # what the read loop records when it queues the message
    fields = {"value": json.dumps({"eventType": "newRecord", "payload": {"recordId": "r1", "orgId": "org-1"}})}

    assert await asyncio.wait_for(consumer._process_message_wrapper("t", "1-0", fields), 20) is True
    assert waiting_while_running == [False], "a running record must not read as waiting to start"

    _assert_settled_inline(handler, store)
    assert scope_log == [("enter", "r1"), ("exit", "r1")]  # entered once the record lease is held, left with the event
    consumer._ack_message.assert_awaited_once()
    consumer._requeue_message.assert_not_called()


async def test_the_kafka_consumer_settles_a_duplicate_inline_under_its_own_record_lease(scope_log: list[tuple[str, str]]) -> None:
    store = _LeaseStore()
    handler = _DuplicateHandler(store)
    consumer = IndexingKafkaConsumer(
        LOG,
        KafkaConsumerConfig(
            topics=["record-events"], client_id="c", group_id="g", auto_offset_reset="earliest",
            enable_auto_commit=False, bootstrap_servers=["broker:9092"], ssl=False, sasl=None,
        ),
        retry_manager=None, producer=None, disposition_sink=None,
    )
    consumer.running = True
    consumer.parsing_semaphore = asyncio.Semaphore(4)
    consumer.indexing_semaphore = asyncio.Semaphore(4)
    consumer._commit_offset = AsyncMock()
    consumer._requeue_message = AsyncMock()
    consumer.message_handler = handler
    consumer.concurrency_manager = store  # type: ignore[assignment]
    message = SimpleNamespace(
        topic="record-events", partition=0, offset=0,
        value=json.dumps({"eventType": "newRecord", "payload": {"recordId": "r1", "orgId": "org-1"}}).encode("utf-8"),
    )

    assert await asyncio.wait_for(consumer._IndexingKafkaConsumer__process_message_wrapper(message), 20) is True

    _assert_settled_inline(handler, store)
    assert scope_log == [("enter", "r1"), ("exit", "r1")]  # entered once the record lease is held, left with the event
    consumer._requeue_message.assert_not_called()


async def test_the_postgres_consumer_settles_a_duplicate_inline_under_its_own_record_lease(scope_log: list[tuple[str, str]]) -> None:
    store = _LeaseStore()
    handler = _DuplicateHandler(store)
    worker = WorkerLoop(LOG, thread_name="test-indexing-worker")
    try:
        consumer = PgMessagingConsumer(
            LOG, RedisStreamsConfig(topics=["t"], group_id="g"), indexing=True, worker=worker,
            concurrency_manager=store,  # type: ignore[arg-type]
        )
        consumer.message_handler = handler  # type: ignore[assignment]

        async def no_slot(_parsed: object) -> None:
            return None

        consumer._take_slot = no_slot  # type: ignore[method-assign]
        parsed = SimpleNamespace(payload={"recordId": "r1", "orgId": "org-1"}, org_ctx=None, requestId="r")

        await asyncio.wait_for(consumer._drive_indexing(parsed, "message:1"), 20)  # type: ignore[arg-type]
    finally:
        worker.stop()

    _assert_settled_inline(handler, store)
    assert scope_log == [("enter", "r1"), ("exit", "r1")]  # entered once the record lease is held, left with the event


async def test_the_postgres_consumer_marks_no_record_held_when_the_delivery_took_no_record_lease() -> None:
    """Without a lease slot the delivery holds nothing, so a write to that record still waits for whoever does (and gives up busy)."""
    store = _LeaseStore()
    leases = RecordLeases()
    leases.bind(store)  # type: ignore[arg-type]
    assert await store.try_acquire("record:r1", "another-delivery", 1, 30)
    outcome: list[str] = []

    async def handler(_message: object) -> AsyncGenerator[PipelineEvent, None]:
        async def current() -> bool:
            return True

        try:
            async with leases.hold("r1", owner="w", wait_s=0.3, still_current=current):
                outcome.append("wrote")
        except RecordBusy:
            outcome.append("busy")
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

    worker = WorkerLoop(LOG, thread_name="test-indexing-worker")
    try:
        consumer = PgMessagingConsumer(LOG, RedisStreamsConfig(topics=["t"], group_id="g"), indexing=True, worker=worker, concurrency_manager=None)
        consumer.message_handler = handler  # type: ignore[assignment]

        async def no_slot(_parsed: object) -> None:
            return None

        consumer._take_slot = no_slot  # type: ignore[method-assign]
        parsed = SimpleNamespace(payload={"recordId": "r1", "orgId": "org-1"}, org_ctx=None, requestId="r")
        await asyncio.wait_for(consumer._drive_indexing(parsed, "message:1"), 20)  # type: ignore[arg-type]
    finally:
        worker.stop()
    assert outcome == ["busy"]
