"""A record that kills the indexing process is given up on after two attempts
that never finished, and nothing else is charged for its crashes.

A crash runs no ``except`` and no ``finally``. These tests stand in for one
the only way a test can: an attempt counted as started (``start_attempt``)
and never finished, which is exactly what a killed process leaves in Redis.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from concurrent.futures import Future
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from app.services.messaging import consumer_concurrency as concurrency
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    RedisStreamsConfig,
    StreamMessage,
    messaging_env,
)
from app.services.messaging.fail_safe_retry_tracker import FailSafeRetryTracker
from app.services.messaging.kafka.config.kafka_config import KafkaConsumerConfig
from app.services.messaging.kafka.consumer.indexing_consumer import (
    IndexingKafkaConsumer,
)
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.messaging.retry_manager import RetryManager
from app.services.messaging.worker_loop import WorkerLoop
from tests.support.log_capture import assert_event_absent, logged_line
from tests.support.settle import SETTLE_S

pytest.importorskip("fakeredis.aioredis")
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis

if TYPE_CHECKING:
    import concurrent.futures
    from collections.abc import AsyncGenerator, Awaitable

LOGGER = logging.getLogger("test-unfinished-attempts")


@pytest.fixture
def tracker() -> RetryManager:
    return RetryManager(LOGGER, redis_client=FakeRedis())


async def _crash(tracker: RetryManager, record_id: str, times: int = 1) -> None:
    """What a process killed mid-attempt leaves behind."""
    for _ in range(times):
        await tracker.start_attempt(record_id)


class TestRetryManager:
    async def test_an_attempt_is_unfinished_from_its_start_until_it_finishes(self, tracker) -> None:
        assert await tracker.start_attempt("r1") == 0
        assert await tracker.unfinished_attempts("r1") == 1

        await tracker.finish_attempt("r1", settled=False)

        assert await tracker.unfinished_attempts("r1") == 0

    async def test_attempts_a_crash_left_add_up_and_the_next_start_reports_them(self, tracker) -> None:
        await _crash(tracker, "r1", times=2)

        assert await tracker.start_attempt("r1") == 2

    async def test_a_finished_attempt_keeps_the_crashes_before_it(self, tracker) -> None:
        await _crash(tracker, "r1")
        await tracker.start_attempt("r1")

        await tracker.finish_attempt("r1", settled=False)

        assert await tracker.unfinished_attempts("r1") == 1

    async def test_settling_forgets_every_unfinished_attempt(self, tracker) -> None:
        await _crash(tracker, "r1", times=2)

        await tracker.finish_attempt("r1", settled=True)

        assert await tracker.unfinished_attempts("r1") == 0

    async def test_a_finish_whose_count_already_expired_leaves_no_negative_count(self, tracker) -> None:
        await tracker.finish_attempt("r1", settled=False)

        assert await tracker.unfinished_attempts("r1") == 0
        assert await tracker.start_attempt("r1") == 0

    async def test_the_count_expires_like_the_other_counters(self, tracker) -> None:
        await tracker.start_attempt("r1")

        ttl = await tracker._client().ttl(tracker._build_key("r1", prefix=RetryManager.UNFINISHED_KEY_PREFIX))

        assert 0 < ttl <= tracker.ttl_seconds


class TestFailSafeTracker:
    async def test_it_passes_the_counts_through_while_the_store_answers(self, tracker) -> None:
        fail_safe = FailSafeRetryTracker(tracker, LOGGER, ttl_seconds=60)

        assert await fail_safe.start_attempt("r1") == 0
        assert await fail_safe.unfinished_attempts("r1") == 1
        await fail_safe.finish_attempt("r1", settled=True)
        assert await tracker.unfinished_attempts("r1") == 0

    async def test_an_unreachable_store_never_gives_up_on_a_record(self) -> None:
        store = AsyncMock(spec=RetryManager)
        store.unfinished_attempts.side_effect = TimeoutError("Timeout connecting to server")
        store.start_attempt.side_effect = TimeoutError("Timeout connecting to server")
        store.finish_attempt.side_effect = TimeoutError("Timeout connecting to server")
        fail_safe = FailSafeRetryTracker(store, LOGGER, ttl_seconds=60)

        assert await fail_safe.unfinished_attempts("r1") == 0
        assert await fail_safe.start_attempt("r1") == 0
        await fail_safe.finish_attempt("r1", settled=False)


class Sink:
    def __init__(self) -> None:
        self.abandoned: list[tuple[str | None, int]] = []
        self.on_abandon = None

    async def on_message_abandoned(self, message: StreamMessage | None, *, reason: str, attempts: int) -> None:
        if self.on_abandon is not None:
            self.on_abandon()
        self.abandoned.append((message.payload.get("recordId") if message else None, attempts))


class Indexer:
    """The record handler: notes which records run at the same time."""

    def __init__(self, tracker: RetryManager, fail: dict[str, BaseException] | None = None) -> None:
        self.tracker = tracker
        self.fail = fail or {}
        self.seen: list[str] = []
        self.running: set[str] = set()
        self.together: list[set[str]] = []
        self.unfinished_while_running: dict[str, int] = {}

    async def __call__(self, message: StreamMessage) -> AsyncGenerator[PipelineEvent, None]:
        record_id = message.payload["recordId"]
        self.seen.append(record_id)
        self.unfinished_while_running[record_id] = await self.tracker.unfinished_attempts(record_id)
        self.running.add(record_id)
        self.together.append(set(self.running))
        try:
            await asyncio.sleep(0.05)
            self.together.append(set(self.running))
            if record_id in self.fail:
                raise self.fail[record_id]
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
        finally:
            self.running.discard(record_id)

    def ran_together(self, a: str, b: str) -> bool:
        return any({a, b} <= seen for seen in self.together)


def _consumer(tracker: RetryManager, sink: Sink, handler: Indexer) -> IndexingRedisStreamsConsumer:
    consumer = IndexingRedisStreamsConsumer(
        LOGGER,
        RedisStreamsConfig(host="localhost", port=6379, client_id="c", group_id="g", topics=["t"]),
        retry_manager=tracker,
        producer=None,
        disposition_sink=sink,
    )
    consumer.running = True
    consumer.parsing_semaphore = asyncio.Semaphore(4)
    consumer.indexing_semaphore = asyncio.Semaphore(4)
    consumer._pending_message_is_owned = AsyncMock(return_value=True)
    consumer._ack_message = AsyncMock()
    consumer._requeue_message = AsyncMock()
    consumer.message_handler = handler
    return consumer


def _record_lease_manager(sink: Sink) -> AsyncMock:
    """Every lease is free; the sink notes whether the record's own lease was let go before it was told."""
    manager = AsyncMock()
    manager.try_acquire.return_value = True
    sink.lease_released_first = []
    sink.on_abandon = lambda: sink.lease_released_first.append(
        any(call.args[0] == "record:r1" for call in manager.release.await_args_list)
    )
    return manager


def _fields(record_id: str) -> dict[str, str]:
    return {"value": json.dumps({"eventType": "newRecord", "payload": {"recordId": record_id}})}


class TestRedisConsumer:
    async def test_a_record_whose_attempts_never_finished_twice_is_failed_without_running(self, tracker) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _consumer(tracker, sink, indexer)
        await _crash(tracker, "r1", times=2)

        result = await consumer._process_message_wrapper("t", "1-0", _fields("r1"))

        assert result is False
        assert indexer.seen == []
        assert sink.abandoned == [("r1", 2)]
        consumer._ack_message.assert_awaited_once_with("t", "1-0")
        assert await tracker.unfinished_attempts("r1") == 0

    async def test_records_with_one_unfinished_attempt_run_one_at_a_time_and_hold_up_no_one_else(
        self, tracker
    ) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _consumer(tracker, sink, indexer)
        await _crash(tracker, "suspect-1")
        await _crash(tracker, "suspect-2")

        results = await asyncio.gather(
            consumer._process_message_wrapper("t", "1-0", _fields("suspect-1")),
            consumer._process_message_wrapper("t", "2-0", _fields("suspect-2")),
            consumer._process_message_wrapper("t", "3-0", _fields("fresh")),
        )

        assert results == [True, True, True]
        assert not indexer.ran_together("suspect-1", "suspect-2")
        assert indexer.ran_together("suspect-1", "fresh") or indexer.ran_together("suspect-2", "fresh")
        assert sink.abandoned == []

    async def test_an_attempt_counts_as_unfinished_only_while_it_runs(self, tracker) -> None:
        indexer = Indexer(tracker)
        consumer = _consumer(tracker, Sink(), indexer)

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is True

        assert indexer.unfinished_while_running == {"r1": 1}
        assert await tracker.unfinished_attempts("r1") == 0

    async def test_indexing_a_record_clears_the_crash_before_it(self, tracker) -> None:
        consumer = _consumer(tracker, Sink(), Indexer(tracker))
        await _crash(tracker, "r1")

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is True

        assert await tracker.unfinished_attempts("r1") == 0

    async def test_a_failed_attempt_is_a_failure_not_a_crash(self, tracker) -> None:
        indexer = Indexer(tracker, fail={"r1": ConnectionError("vector store unreachable")})
        consumer = _consumer(tracker, Sink(), indexer)

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is False

        assert await tracker.unfinished_attempts("r1") == 0
        assert await tracker.get_count("1-0") == 1
        consumer._requeue_message.assert_awaited_once()

    async def test_a_delivery_that_waits_out_its_records_lease_starts_no_attempt(self, tracker) -> None:
        indexer = Indexer(tracker)
        consumer = _consumer(tracker, Sink(), indexer)
        manager = AsyncMock()

        async def try_acquire(pool, _owner, _limit, _lease_seconds) -> bool:
            return not pool.startswith("record:")

        manager.try_acquire.side_effect = try_acquire
        consumer.concurrency_manager = manager
        with (
            patch.object(
                type(messaging_env), "record_lease_wait_seconds", new_callable=PropertyMock, return_value=0.05,
            ),
            patch.object(
                type(messaging_env), "concurrency_acquire_poll_seconds", new_callable=PropertyMock, return_value=0.01,
            ),
        ):
            assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is False

        assert indexer.seen == []
        assert await tracker.unfinished_attempts("r1") == 0

    async def test_giving_up_lets_go_of_the_records_lease_before_failing_it(self, tracker) -> None:
        """The sink fails an IN_PROGRESS record only when no live holder has its lease."""
        sink = Sink()
        consumer = _consumer(tracker, sink, Indexer(tracker))
        manager = AsyncMock()
        manager.try_acquire.return_value = True
        consumer.concurrency_manager = manager
        released_before_failing: list[bool] = []
        sink.on_abandon = lambda: released_before_failing.append(
            any(call.args[0] == "record:r1" for call in manager.release.await_args_list)
        )
        await _crash(tracker, "r1", times=2)

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is False

        assert sink.abandoned == [("r1", 2)]
        assert released_before_failing == [True]

    async def test_a_record_whose_last_attempt_fails_is_given_up_after_its_lease_is_let_go(self, tracker) -> None:
        """Holding its own lease while it told the sink, the delivery read as a live holder: the record stayed
        IN_PROGRESS, its counters were cleared, and the stale scan handed it out again with a fresh budget, for ever."""
        sink = Sink()
        consumer = _consumer(tracker, sink, Indexer(tracker, fail={"r1": ConnectionError("stream read timed out")}))
        consumer.concurrency_manager = _record_lease_manager(sink)
        for _ in range(messaging_env.max_delivery_attempts - 1):
            await tracker.increment_and_check("1-0", messaging_env.max_delivery_attempts)

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is False

        assert sink.abandoned == [("r1", messaging_env.max_delivery_attempts)]
        assert sink.lease_released_first == [True]

    async def test_redis_delivery_counts_no_longer_drop_entries(self, tracker) -> None:
        """Every restart claims every entry the dead consumer held, adding one each."""
        sink = Sink()
        consumer = _consumer(tracker, sink, Indexer(tracker))
        consumer.redis = AsyncMock()
        consumer.redis.xpending_range = AsyncMock(return_value=[{"times_delivered": 25}])

        assert await consumer._should_dead_letter("t", "5-0", stable_message_id="5-0") is False

        assert sink.abandoned == []
        consumer.redis.xack.assert_not_called()

    async def test_a_record_handed_back_for_ever_without_a_parse_slot_is_failed(self, tracker) -> None:
        indexer = Indexer(tracker, fail={"r1": concurrency.ParseAdmissionTimeout("light_parse", 1.0)})
        sink = Sink()
        consumer = _consumer(tracker, sink, indexer)
        for _ in range(messaging_env.redis_max_deliveries - 1):
            await tracker.record_delivery("1-0")

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is False

        assert sink.abandoned == [("r1", messaging_env.redis_max_deliveries)]
        consumer._ack_message.assert_awaited_once_with("t", "1-0")
        consumer._requeue_message.assert_not_called()


class _Message:
    def __init__(self, record_id: str, offset: int) -> None:
        self.topic, self.partition, self.offset = "record-events", 0, offset
        self.value = json.dumps({"eventType": "newRecord", "payload": {"recordId": record_id}}).encode("utf-8")


def _kafka_consumer(tracker, sink: Sink, handler: Indexer) -> IndexingKafkaConsumer:
    consumer = IndexingKafkaConsumer(
        LOGGER,
        KafkaConsumerConfig(
            topics=["record-events"], client_id="c", group_id="g", auto_offset_reset="earliest",
            enable_auto_commit=False, bootstrap_servers=["broker:9092"], ssl=False, sasl=None,
        ),
        retry_manager=tracker,
        producer=None,
        disposition_sink=sink,
    )
    consumer.running = True
    consumer.parsing_semaphore = asyncio.Semaphore(4)
    consumer.indexing_semaphore = asyncio.Semaphore(4)
    consumer._commit_offset = AsyncMock()
    consumer._requeue_message = AsyncMock()
    consumer.message_handler = handler
    return consumer


async def _run(consumer: IndexingKafkaConsumer, record_id: str, offset: int = 0) -> bool:
    return await consumer._IndexingKafkaConsumer__process_message_wrapper(_Message(record_id, offset))


class TestKafkaConsumer:
    async def test_a_record_with_no_handler_is_given_up_after_its_lease_is_let_go(self, tracker) -> None:
        sink = Sink()
        consumer = _kafka_consumer(tracker, sink, Indexer(tracker))
        consumer.message_handler = None
        consumer.concurrency_manager = _record_lease_manager(sink)

        assert await _run(consumer, "r1") is False

        assert [record for record, _ in sink.abandoned] == ["r1"]
        assert sink.lease_released_first == [True]

    async def test_a_record_whose_last_attempt_fails_is_given_up_after_its_lease_is_let_go(self, tracker) -> None:
        sink = Sink()
        consumer = _kafka_consumer(tracker, sink, Indexer(tracker, fail={"r1": ConnectionError("stream read timed out")}))
        consumer.concurrency_manager = _record_lease_manager(sink)
        for _ in range(messaging_env.max_delivery_attempts - 1):
            await tracker.increment_and_check("record-events-0-0", messaging_env.max_delivery_attempts)

        assert await _run(consumer, "r1") is False

        assert sink.abandoned == [("r1", messaging_env.max_delivery_attempts)]
        assert sink.lease_released_first == [True]

    async def test_a_record_whose_attempts_never_finished_twice_is_failed_and_committed_without_running(
        self, tracker
    ) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _kafka_consumer(tracker, sink, indexer)
        await _crash(tracker, "r1", times=2)

        assert await _run(consumer, "r1") is False

        assert indexer.seen == []
        assert sink.abandoned == [("r1", 2)]
        consumer._commit_offset.assert_awaited_once()
        assert await tracker.unfinished_attempts("r1") == 0

    async def test_records_with_one_unfinished_attempt_run_one_at_a_time_and_hold_up_no_one_else(
        self, tracker
    ) -> None:
        indexer = Indexer(tracker)
        consumer = _kafka_consumer(tracker, Sink(), indexer)
        await _crash(tracker, "suspect-1")
        await _crash(tracker, "suspect-2")

        results = await asyncio.gather(
            _run(consumer, "suspect-1", 0), _run(consumer, "suspect-2", 1), _run(consumer, "fresh", 2),
        )

        assert results == [True, True, True]
        assert not indexer.ran_together("suspect-1", "suspect-2")
        assert indexer.ran_together("suspect-1", "fresh") or indexer.ran_together("suspect-2", "fresh")
        assert [await tracker.unfinished_attempts(r) for r in ("suspect-1", "suspect-2", "fresh")] == [0, 0, 0]

    def _lease_never_free(self, consumer) -> None:
        manager = AsyncMock()

        async def try_acquire(pool, _owner, _limit, _lease_seconds) -> bool:
            return not pool.startswith("record:")

        manager.try_acquire.side_effect = try_acquire
        consumer.concurrency_manager = manager

    @staticmethod
    def _short_lease_wait() -> tuple:
        return (
            patch.object(
                type(messaging_env), "record_lease_wait_seconds", new_callable=PropertyMock, return_value=0.05,
            ),
            patch.object(
                type(messaging_env), "concurrency_acquire_poll_seconds", new_callable=PropertyMock, return_value=0.01,
            ),
        )

    async def test_a_delivery_that_waits_out_its_records_lease_is_requeued_uncounted(self, tracker) -> None:
        indexer = Indexer(tracker)
        consumer = _kafka_consumer(tracker, Sink(), indexer)
        self._lease_never_free(consumer)
        wait, poll = self._short_lease_wait()
        with wait, poll:
            assert await _run(consumer, "r1") is False

        assert indexer.seen == []
        assert await tracker.unfinished_attempts("r1") == 0
        assert await tracker.record_delivery("record-events-0-0") == 1
        consumer._requeue_message.assert_awaited_once()
        assert consumer._requeue_message.await_args.kwargs["delay_s"] == 0.05
        consumer._commit_offset.assert_awaited_once()

    async def test_a_failed_hand_back_raises_so_fifo_seeks_back_and_commits_nothing(self, tracker) -> None:
        consumer = _kafka_consumer(tracker, Sink(), Indexer(tracker))
        self._lease_never_free(consumer)
        consumer._requeue_message = AsyncMock(side_effect=RuntimeError("broker unavailable"))
        wait, poll = self._short_lease_wait()
        with wait, poll, pytest.raises(RuntimeError, match="broker unavailable"):
            await _run(consumer, "r1")

        consumer._commit_offset.assert_not_awaited()

    async def test_a_held_lease_never_fails_the_record_however_long_it_lasts(self, tracker) -> None:
        sink = Sink()
        consumer = _kafka_consumer(tracker, sink, Indexer(tracker))
        self._lease_never_free(consumer)
        wait, poll = self._short_lease_wait()
        with wait, poll:
            for _ in range(messaging_env.redis_max_deliveries + 2):
                assert await _run(consumer, "r1") is False

        assert sink.abandoned == []
        assert consumer._requeue_message.await_count == messaging_env.redis_max_deliveries + 2

    async def test_shutdown_during_the_lease_wait_leaves_the_offset_for_redelivery(self, tracker) -> None:
        consumer = _kafka_consumer(tracker, Sink(), Indexer(tracker))
        self._lease_never_free(consumer)
        consumer._IndexingKafkaConsumer__resolve_offset = AsyncMock()
        real_acquire = consumer._acquire_distributed_slot

        async def stop_on_record_lease(pool, *args, **kwargs) -> bool:
            if pool.startswith("record:"):
                consumer.running = False
                return False
            return await real_acquire(pool, *args, **kwargs)

        consumer._acquire_distributed_slot = stop_on_record_lease
        assert await _run(consumer, "r1") is False

        consumer._requeue_message.assert_not_awaited()
        assert consumer._IndexingKafkaConsumer__resolve_offset.await_args.kwargs["done"] is False

    async def test_a_record_handed_back_for_ever_without_a_parse_slot_is_failed(self, tracker) -> None:
        indexer = Indexer(tracker, fail={"r1": concurrency.ParseAdmissionTimeout("light_parse", 1.0)})
        sink = Sink()
        consumer = _kafka_consumer(tracker, sink, indexer)
        for _ in range(messaging_env.redis_max_deliveries - 1):
            await tracker.record_delivery("record-events-0-0")

        assert await _run(consumer, "r1") is False

        assert sink.abandoned == [("r1", messaging_env.redis_max_deliveries)]
        consumer._requeue_message.assert_not_called()
        consumer._commit_offset.assert_awaited_once()

    async def test_attempt_counts_that_cannot_be_read_or_written_do_not_block_indexing(self) -> None:
        store = AsyncMock(spec=RetryManager)
        store.get_count.return_value = 0
        for name in ("unfinished_attempts", "start_attempt", "finish_attempt"):
            getattr(store, name).side_effect = ConnectionError("redis down")
        indexer = Indexer(RetryManager(LOGGER, redis_client=FakeRedis()))
        consumer = _kafka_consumer(store, Sink(), indexer)

        assert await _run(consumer, "r1") is True

        assert indexer.seen == ["r1"]


class TestSuspectLockAcrossRestarts:
    """A consumer started again runs on a new worker loop; its suspect lock must too."""

    @pytest.mark.parametrize("build", [_consumer, _kafka_consumer])
    def test_a_restarted_consumer_can_hold_suspects_back_again(self, build, tracker) -> None:
        consumer = build(tracker, Sink(), Indexer(tracker))

        async def contend() -> None:
            await consumer._suspects.acquire()
            waiter = asyncio.ensure_future(consumer._suspects.acquire())
            await asyncio.sleep(0)
            consumer._suspects.release()
            await waiter
            consumer._suspects.release()

        for _ in range(2):
            loop = asyncio.new_event_loop()
            try:
                consumer._on_worker_loop_started(loop)
                loop.run_until_complete(contend())
            finally:
                loop.close()


class _ProcessTracker(FailSafeRetryTracker):
    """One process's retry tracker, as the factory builds it: it owns (and closes) its own Redis client.
    ``closed`` is set once it has closed it."""

    def __init__(self, server: FakeServer) -> None:
        inner = RetryManager(LOGGER, redis_client=FakeRedis(server=server))
        inner._owns_client = True
        super().__init__(inner, LOGGER, ttl_seconds=60)
        self.closed = threading.Event()

    async def cleanup(self) -> None:
        await super().cleanup()
        self.closed.set()


class StuckIndexer:
    """A record still being indexed when the stop arrives: it ends only when cancelled. Its way out lasts until
    ``way_out`` is set or ``bound`` seconds pass, and further cancels do not cut it short."""

    def __init__(self, way_out: threading.Event | None = None, bound: float = 0.0) -> None:
        self.started = threading.Event()
        self.way_out, self.bound = way_out, bound

    async def __call__(self, message: StreamMessage) -> AsyncGenerator[PipelineEvent, None]:
        self.started.set()
        try:
            await asyncio.Event().wait()
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="never"))
        finally:
            if self.way_out is not None:
                out = asyncio.ensure_future(asyncio.to_thread(self.way_out.wait, self.bound))
                while not out.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.shield(out)


# How long a cut-short record's way out may take when nothing ends it sooner; far inside RELEASE_TIMEOUT_S.
CLEANUP_S = 1.0


def _redis_delivery(consumer: IndexingRedisStreamsConsumer, delivery: int):  # noqa: ANN202
    return consumer._process_message_wrapper("t", f"{delivery}-0", _fields("r1"))


def _kafka_delivery(consumer: IndexingKafkaConsumer, delivery: int):  # noqa: ANN202
    return consumer._IndexingKafkaConsumer__process_message_wrapper(_Message("r1", delivery))


BROKERS = [
    pytest.param(_consumer, _redis_delivery, id="redis_streams"),
    pytest.param(_kafka_consumer, _kafka_delivery, id="kafka"),
]


class _Process:
    """One indexing process as the image runs it: the record consumer on the shared WorkerLoop, a tracker of its
    own, and indexing_main's shutdown order. Redis is a FakeServer every process shares."""

    def __init__(self, server: FakeServer, build, deliver, indexer: StuckIndexer | None = None) -> None:
        self.tracker = _ProcessTracker(server)
        # Its way out lasts until the tracker has closed: a stop that does not wait for it finishes nothing.
        self.indexer = indexer or StuckIndexer(self.tracker.closed, CLEANUP_S)
        self.sink = Sink()
        self.consumer = build(self.tracker, self.sink, self.indexer)
        self.deliver = deliver
        self.worker = WorkerLoop(LOGGER)

    async def start_record(self, delivery: int) -> concurrent.futures.Future[bool]:
        consumer, loop = self.consumer, self.worker.start()
        consumer._shared_worker = self.worker
        consumer.worker_loop = loop
        consumer.main_loop = asyncio.get_running_loop()
        self.worker.call(lambda: consumer._on_worker_loop_started(loop))
        future = asyncio.run_coroutine_threadsafe(self.deliver(consumer, delivery), loop)
        with consumer._futures_lock:
            consumer._active_futures.add(future)
        future.add_done_callback(lambda f: consumer._active_futures.discard(f))
        assert await asyncio.to_thread(self.indexer.started.wait, SETTLE_S), "the record never started"
        return future

    async def stop_consumer(self) -> None:
        from app.indexing_main import _stop_consumers_then_shared_resources

        # No drain: the record is one that would outlast any drain window.
        with patch.object(type(messaging_env), "shutdown_task_timeout", new_callable=PropertyMock, return_value=0.0):
            await _stop_consumers_then_shared_resources([("record", self.consumer, None)], LOGGER)

    async def sigterm(self) -> None:
        await self.stop_consumer()
        await self.worker.aclose()  # the lifespan closes the shared loop after the clients bound to it


async def _planned_stop_mid_record(server: FakeServer, build, deliver, delivery: int) -> _Process:
    process = _Process(server, build, deliver)
    await process.start_record(delivery)
    await process.sigterm()
    return process


def _unfinished(server: FakeServer) -> Awaitable[int]:
    return RetryManager(LOGGER, redis_client=FakeRedis(server=server)).unfinished_attempts("r1")


def _assert_timed_out_logged_only_at(caplog: pytest.LogCaptureFixture, level: int) -> None:
    event = "Task timed out during shutdown"
    line = logged_line(caplog.records, level, event)
    assert line.getMessage() == event
    assert_event_absent([r for r in caplog.records if r is not line], event)


class TestPlannedStop:
    """A planned stop (SIGTERM, ``docker compose stop``) releases the records it cuts short: they are redelivered,
    and their attempts are finished, so two restarts do not give a healthy record up as a crash."""

    @pytest.mark.parametrize(("build", "deliver"), BROKERS)
    async def test_two_planned_stops_mid_record_do_not_give_the_record_up(self, build, deliver) -> None:
        server = FakeServer()
        for delivery in (1, 2):
            await _planned_stop_mid_record(server, build, deliver, delivery)

        tracker = RetryManager(LOGGER, redis_client=FakeRedis(server=server))
        sink, indexer = Sink(), Indexer(tracker)
        assert await deliver(build(tracker, sink, indexer), 3) is True

        assert sink.abandoned == []
        assert indexer.seen == ["r1"]

    @pytest.mark.parametrize(("build", "deliver"), BROKERS)
    async def test_a_planned_stop_finishes_the_attempt_it_cut_short(self, build, deliver) -> None:
        server = FakeServer()
        await _planned_stop_mid_record(server, build, deliver, 1)

        assert await _unfinished(server) == 0

    @pytest.mark.parametrize(("build", "deliver"), BROKERS)
    async def test_a_planned_stop_keeps_the_crash_before_it(self, build, deliver) -> None:
        server = FakeServer()
        await _crash(RetryManager(LOGGER, redis_client=FakeRedis(server=server)), "r1")

        await _planned_stop_mid_record(server, build, deliver, 1)

        assert await _unfinished(server) == 1

    @pytest.mark.parametrize(("build", "deliver"), BROKERS)
    async def test_a_planned_stop_leaves_the_message_for_redelivery(self, build, deliver) -> None:
        process = await _planned_stop_mid_record(FakeServer(), build, deliver, 1)

        settle = process.consumer._ack_message if build is _consumer else process.consumer._commit_offset
        settle.assert_not_awaited()
        process.consumer._requeue_message.assert_not_awaited()
        assert process.sink.abandoned == []

    @pytest.mark.parametrize(("build", "deliver"), BROKERS)
    async def test_a_record_the_stop_releases_is_logged_at_info(self, build, deliver, caplog) -> None:
        with caplog.at_level(logging.INFO, LOGGER.name):
            await _planned_stop_mid_record(FakeServer(), build, deliver, 1)

        _assert_timed_out_logged_only_at(caplog, logging.INFO)

    @pytest.mark.parametrize(("build", "deliver"), BROKERS)
    async def test_a_record_the_stop_cannot_release_is_logged_at_warning(self, build, deliver, tracker, caplog) -> None:
        """With no running worker loop nothing cancels the record, and no other line says so."""
        consumer = build(tracker, Sink(), Indexer(tracker))
        stopped_loop = MagicMock()
        stopped_loop.is_running.return_value = False

        for loop in (None, stopped_loop):
            caplog.clear()
            consumer.worker_loop = loop
            consumer._active_futures.add(Future())
            with (
                patch.object(type(messaging_env), "shutdown_task_timeout", new_callable=PropertyMock, return_value=0.0),
                caplog.at_level(logging.INFO, LOGGER.name),
            ):
                consumer._wait_for_active_futures()
            consumer._active_futures.clear()

            _assert_timed_out_logged_only_at(caplog, logging.WARNING)

    @pytest.mark.parametrize(("build", "deliver"), BROKERS)
    async def test_a_record_whose_way_out_hangs_does_not_hold_the_stop(self, build, deliver, caplog) -> None:
        server = FakeServer()
        let_go = threading.Event()
        process = _Process(server, build, deliver, StuckIndexer(let_go, SETTLE_S))
        future = await process.start_record(1)

        with patch.object(concurrency, "RELEASE_TIMEOUT_S", 0.2), caplog.at_level(logging.WARNING, LOGGER.name):
            await process.stop_consumer()

        assert "1 record(s) still unwinding" in caplog.text
        assert await _unfinished(server) == 1  # counted, as after a crash
        assert future.cancelled()  # the stop gave up on it rather than leave it pending
        let_go.set()
        await asyncio.gather(asyncio.wrap_future(future), return_exceptions=True)
        await process.worker.aclose()

    async def test_a_stop_releases_only_its_own_consumers_records(self) -> None:
        """The record and priority consumers share one worker loop; stopping one leaves the other's records be."""
        server, other_server = FakeServer(), FakeServer()
        stopped = _Process(server, _consumer, _redis_delivery)
        running = _Process(other_server, _consumer, _redis_delivery)
        running.worker = stopped.worker
        running_future = await running.start_record(1)
        await stopped.start_record(1)

        await stopped.stop_consumer()

        assert not running_future.done()
        assert await _unfinished(other_server) == 1
        await running.sigterm()

    async def test_control_a_killed_process_still_leaves_its_attempt_counted(self) -> None:
        """A crash (SIGKILL, OOM) runs no finally, so its attempt stays counted."""
        server = FakeServer()
        indexer = StuckIndexer()
        consumer = _consumer(_ProcessTracker(server), Sink(), indexer)
        task = asyncio.ensure_future(_redis_delivery(consumer, 1))
        assert await asyncio.to_thread(indexer.started.wait, SETTLE_S)
        assert await _unfinished(server) == 1
        consumer.retry_manager = None  # the dead process's late writes never land
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert await _unfinished(server) == 1


class _GatedTracker:
    def __init__(self) -> None:
        self.entered, self.gate = asyncio.Event(), asyncio.Event()
        self.finished: list[tuple[str, bool]] = []

    async def finish_charged_attempt(self, work_key: str, *, settled: bool, epoch: str, token: str = "") -> None:
        self.entered.set()
        await self.gate.wait()
        self.finished.append((work_key, settled))


class TestFinishAttempt:
    async def test_a_cancel_during_the_finish_waits_for_the_write_before_the_task_ends(self) -> None:
        """A stop's release can land on a record already finishing; it waits for the task, not for the write."""
        tracker = _GatedTracker()
        task = asyncio.ensure_future(
            concurrency.finish_charged_attempt(SimpleNamespace(retry_manager=tracker), "r1", settled=True)
        )
        await tracker.entered.wait()

        task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)  # yields only: a task the cancel ended is done after one
        assert not task.done()
        tracker.gate.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert tracker.finished == [("r1", True)]


class TestRecordTasks:
    def test_a_drain_that_left_nothing_running_never_calls_into_the_worker_loop(self) -> None:
        loop = MagicMock()
        with patch.object(asyncio, "run_coroutine_threadsafe") as hop:
            concurrency.RecordTasks().release(loop, [], LOGGER)

        hop.assert_not_called()

    async def test_a_record_that_ended_is_no_longer_held(self) -> None:
        """Every record a consumer runs passes through it: one it kept after the end would leak for the process's life."""
        tasks = concurrency.RecordTasks()

        async def record() -> None:
            with tasks.track():
                assert tasks._tasks == {asyncio.current_task()}

        await asyncio.ensure_future(record())

        assert tasks._tasks == set()
