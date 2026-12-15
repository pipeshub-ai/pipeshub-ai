"""The priority lane on PostgreSQL: a second consumer instance with a lease cap of its own. There is no
per-org share and no backpressure pause on this broker, for the normal consumer either."""

from __future__ import annotations

import asyncio
import contextlib
from logging import getLogger
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from app.services.messaging.config import (
    ConsumerType,
    MessageBrokerType,
    RedisStreamsConfig,
    Topic,
)
from app.services.messaging.consumer_concurrency import (
    AdmissionBacklog,
    PriorityLane,
    lease_meter_of,
)
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.postgres.consumer import PgMessagingConsumer

LOG = getLogger("pg-priority")
CFG = RedisStreamsConfig(topics=[Topic.RECORD_EVENTS_PRIORITY.value], group_id="records_priority_consumer_group")
LANE = PriorityLane(heavy_limit=1, light_limit=3, workers=2)


def _consumer(lane: PriorityLane | None = LANE, **kwargs: object) -> PgMessagingConsumer:
    return PgMessagingConsumer(LOG, CFG, indexing=True, priority_lane=lane, **kwargs)  # type: ignore[arg-type]


def test_the_factory_builds_a_lane_consumer() -> None:
    consumer = MessagingFactory.create_consumer(
        LOG, CFG, broker_type=MessageBrokerType.POSTGRES, consumer_type=ConsumerType.INDEXING, priority_lane=LANE,
    )

    assert isinstance(consumer, PgMessagingConsumer)
    assert consumer.priority_lane is LANE


def test_it_runs_no_more_handlers_than_its_cap() -> None:
    assert _consumer()._concurrency() == 4
    assert _consumer(None)._concurrency() > 0  # the normal consumer keeps MAX_CONCURRENT_INDEXING


def test_the_topic_is_not_ordered_like_record_events(monkeypatch) -> None:
    monkeypatch.delenv("PG_QUEUE_ORDERED_TOPICS", raising=False)
    ordered = {"record-events"}

    topic = Topic.RECORD_EVENTS_PRIORITY.value
    assert not (topic in ordered or topic.split(".")[0] in ordered)


async def test_it_takes_its_cluster_slot_from_a_pool_of_its_own() -> None:
    manager = MagicMock(try_acquire=AsyncMock(return_value=True))
    consumer = _consumer(concurrency_manager=manager)
    consumer.running = True

    slot = await consumer._take_slot(MagicMock())

    assert slot is not None and slot[0] == "indexing:priority"
    pool, _owner, limit, _seconds = manager.try_acquire.await_args.args
    # 4 records in a process, two processes in the container.
    assert (pool, limit) == ("indexing:priority", 8)


async def test_the_wait_for_the_cluster_slot_is_measured_through_the_lease_meter() -> None:
    manager = MagicMock(try_acquire=AsyncMock(side_effect=[False, True]))  # refused once, then granted after the 0.5 s poll
    consumer = _consumer(concurrency_manager=manager)
    consumer.running = True

    assert await consumer._take_slot(MagicMock()) is not None

    reading = lease_meter_of(consumer).snapshot()
    assert reading.records_total == 1 and 0.4 < reading.wait_total_s < 2.0 and reading.waiting == 0


async def test_a_slot_granted_at_once_counts_as_a_record_that_did_not_wait() -> None:
    consumer = _consumer(concurrency_manager=MagicMock(try_acquire=AsyncMock(return_value=True)))
    consumer.running = True

    await consumer._take_slot(MagicMock())

    reading = lease_meter_of(consumer).snapshot()
    assert reading.records_total == 1 and reading.wait_total_s == 0.0


async def test_a_cancelled_wait_for_the_slot_leaves_the_meter() -> None:
    consumer = _consumer(concurrency_manager=MagicMock(try_acquire=AsyncMock(return_value=False)))
    consumer.running = True
    task = asyncio.ensure_future(consumer._take_slot(MagicMock()))
    await asyncio.sleep(0.1)
    assert lease_meter_of(consumer).snapshot().waiting == 1
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert lease_meter_of(consumer).snapshot().waiting == 0


def test_a_host_that_measures_nothing_has_no_meter() -> None:
    assert lease_meter_of(object()) is None  # a missing signal, not a zero wait


def test_a_host_with_an_admission_backlog_gives_the_meter_of_the_backlog() -> None:
    backlog = AdmissionBacklog()
    assert lease_meter_of(SimpleNamespace(admission_backlog=backlog)) is backlog.lease_meter
