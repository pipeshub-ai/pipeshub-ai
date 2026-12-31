"""The indexing consumers connect side by side, and none takes a message before all are connected."""
from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.messaging.config import MessageBrokerType
from tests.support.eventually import until

if TYPE_CHECKING:
    from collections.abc import Iterator

RECORD, PRIORITY, STAGE, FOLLOWERS = "record", "priority", "stage", "followers"


class World:
    """``start_kafka_consumers`` over consumers whose connecting the test decides."""

    def __init__(self) -> None:
        super().__init__()
        self.connect: dict[str, Any] = {}
        self.connecting: list[str] = []
        self.at_gate: list[str] = []
        self.working: list[str] = []
        self.stopped: list[str] = []
        self.gate: asyncio.Event | None = None
        self.tasks: list[asyncio.Task] = []
        runtime = MagicMock()
        runtime.registry.names.return_value = ("classify",)
        runtime.registry.topic_for.side_effect = lambda name: f"pipeline.{name}"
        runtime.stage_limits = {"classify": 2}
        self.container = MagicMock(sql_pipeline_chain=None, late_consumer_starts=None)
        self.container.connector_off_filter = AsyncMock(return_value=None)
        self.container.pipeline_runtime.return_value = runtime

    def create_consumer(self, **kwargs: Any) -> MagicMock:  # noqa: ANN401
        name = (PRIORITY if kwargs.get("priority_lane") else STAGE if kwargs.get("stage_admission")
                else RECORD if kwargs.get("fairness") else FOLLOWERS)
        self.gate = gate = kwargs["work_may_begin"]

        async def work() -> None:
            self.at_gate.append(name)
            await gate.wait()
            self.working.append(name)

        async def start(_handler: object) -> None:
            self.connecting.append(name)
            step = self.connect.get(name)
            if step is not None:
                await step()
            self.tasks.append(asyncio.create_task(work()))

        async def stop() -> None:
            self.stopped.append(name)

        return MagicMock(start=start, stop=stop, concurrency_manager=None, retry_manager=None)


@pytest.fixture
def world() -> Iterator[World]:
    made = World()
    config = SimpleNamespace(group_id="records", topics=["record-events"])
    with contextlib.ExitStack() as on:
        for name, value in {
            "_start_record_title_consumer": AsyncMock(),
            "start_precision_check": AsyncMock(return_value=(None, MagicMock())),
            "_bind_fleet_state": AsyncMock(),
            "_run_provider_hold_leader": AsyncMock(),
            "get_message_broker_type": MagicMock(return_value=MessageBrokerType.REDIS),
            "indexing_fairness": MagicMock(return_value=MagicMock()),
            "MessagingUtils._get_redis_config": AsyncMock(),
            "MessagingUtils.create_producer_config_from_service": AsyncMock(return_value={}),
            "MessagingUtils.create_record_consumer_config": AsyncMock(return_value=config),
            "MessagingUtils.create_consumer_config": AsyncMock(return_value={}),
            "KafkaUtils.create_record_event_handler": AsyncMock(),
            "KafkaUtils.create_record_message_handler": AsyncMock(),
            "MessagingFactory.create_retry_manager": MagicMock(return_value=MagicMock(initialize=AsyncMock(), cleanup=AsyncMock())),
            "MessagingFactory.create_lease_manager": MagicMock(return_value=MagicMock(initialize=AsyncMock(), cleanup=AsyncMock())),
            "MessagingFactory.create_producer": MagicMock(return_value=MagicMock(initialize=AsyncMock(), cleanup=AsyncMock())),
            "MessagingFactory.create_admin": MagicMock(return_value=MagicMock(ensure_topics_exist=AsyncMock())),
            "MessagingFactory.create_consumer": made.create_consumer,
        }.items():
            on.enter_context(patch(f"app.indexing_main.{name}", new=value))
        yield made


async def test_none_works_before_the_last_one_is_connected(world: World) -> None:
    from app.indexing_main import start_kafka_consumers

    connected = asyncio.Event()
    world.connect[FOLLOWERS] = connected.wait
    starting = asyncio.create_task(start_kafka_consumers(world.container))
    assert await until(lambda: sorted(world.at_gate) == sorted([RECORD, PRIORITY, STAGE]))
    assert world.working == [] and not starting.done()

    connected.set()
    consumers = await starting
    assert consumers[0][0] == "record"
    assert await until(lambda: sorted(world.working) == sorted([RECORD, PRIORITY, STAGE, FOLLOWERS]))


async def test_a_slow_consumer_does_not_hold_the_others_connecting(world: World) -> None:
    from app.indexing_main import start_kafka_consumers

    connected = asyncio.Event()
    world.connect[RECORD] = connected.wait
    starting = asyncio.create_task(start_kafka_consumers(world.container))
    assert await until(lambda: {PRIORITY, STAGE, FOLLOWERS} <= set(world.connecting))
    connected.set()
    await starting


@pytest.mark.parametrize("broken", [RECORD, STAGE])
async def test_a_consumer_that_fails_ends_the_start_with_nothing_worked(world: World, broken: str) -> None:
    from app.indexing_main import start_kafka_consumers

    world.connect[broken] = AsyncMock(side_effect=ConnectionError("refused"))
    with pytest.raises(ConnectionError):
        await start_kafka_consumers(world.container)
    assert world.working == []
    assert {RECORD, PRIORITY} <= set(world.stopped)


async def test_a_priority_consumer_that_fails_is_retried_while_the_rest_work(world: World) -> None:
    from app.indexing_main import start_kafka_consumers, stop_kafka_consumers

    world.connect[PRIORITY] = AsyncMock(side_effect=[ConnectionError("refused"), None])
    with patch("app.indexing_main._TOPIC_RETRY_FIRST_S", 0.01):
        consumers = await start_kafka_consumers(world.container)
        assert await until(lambda: PRIORITY in world.working)
    assert {RECORD, STAGE, FOLLOWERS} <= set(world.working)
    world.container.kafka_consumers = consumers
    await stop_kafka_consumers(world.container)


async def test_a_stage_that_hangs_does_not_hold_records_back_and_joins_later(world: World) -> None:
    from app.indexing_main import start_kafka_consumers

    connected = asyncio.Event()
    world.connect[STAGE] = connected.wait
    with patch("app.indexing_main._SIDE_CONSUMERS_WAIT_S", 0.05):
        await start_kafka_consumers(world.container)
    assert await until(lambda: {RECORD, PRIORITY} <= set(world.working))
    assert STAGE not in world.working
    connected.set()
    assert await until(lambda: {STAGE, FOLLOWERS} <= set(world.working))


async def test_a_late_stage_that_fails_after_all_is_started_again(world: World) -> None:
    from app.indexing_main import start_kafka_consumers

    release, tries = asyncio.Event(), []

    async def connect() -> None:
        tries.append(1)
        if len(tries) == 1:
            await release.wait()
            raise ConnectionError("refused")

    world.connect[STAGE] = connect
    with patch("app.indexing_main._SIDE_CONSUMERS_WAIT_S", 0.05), patch("app.indexing_main._TOPIC_RETRY_FIRST_S", 0.01):
        await start_kafka_consumers(world.container)
        release.set()
        assert await until(lambda: {STAGE, FOLLOWERS} <= set(world.working))


@pytest.mark.parametrize("hanging", [RECORD, PRIORITY, FOLLOWERS])
async def test_a_stop_while_one_hangs_stops_every_consumer_with_nothing_worked(world: World, hanging: str) -> None:
    from app.indexing_main import start_kafka_consumers

    world.connect[hanging] = asyncio.Event().wait
    starting = asyncio.create_task(start_kafka_consumers(world.container))
    assert await until(lambda: len(world.connecting) == 4)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(starting, 5)
    assert sorted(world.stopped) == sorted([RECORD, PRIORITY, STAGE, FOLLOWERS])
    assert world.working == []


async def test_a_stop_during_the_start_undoes_what_was_started() -> None:
    from app.indexing_main import lifespan

    app, undone = MagicMock(), AsyncMock()
    with (
        patch("app.indexing_main._start_service", AsyncMock(side_effect=asyncio.CancelledError)),
        patch("app.indexing_main._stop_service", undone),
        pytest.raises(asyncio.CancelledError),
    ):
        async with lifespan(app):
            pytest.fail("entered")
    undone.assert_awaited_once_with(app)
