"""An update whose hand-over finds the id of the stored copy busy, through the Redis Streams producer and consumer.

A message that the consumer hands back is published as a new one with a new event id, so an update that is handed back after its file was finished
is indexed twice. The content is read once here, and the files that wait for it get the result.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from redis.asyncio import Redis

from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    RedisStreamsConfig,
)
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.messaging.redis_streams.producer import RedisStreamsProducer
from app.services.messaging.scheduling.interface import FairSchedulerConfig
from app.services.resource_governor.models import ParseTier
from tests.integration.graph_db.finished_copy_of_other_content_contract import (
    AFTER,
    Runs,
    _all_share_the_copy_of_the_first,
    _busy_once,
    _files_wait,
)
from tests.integration.graph_db.waiting_file_keeps_its_index_contract import (
    World,
    make_world,
)
from tests.support.require_service import missing_when_required

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from app.services.messaging.config import StreamMessage

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
LOG = logging.getLogger("finished-copy-hand-back")


@pytest.fixture
async def world(pg_required: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[World]:
    async for w in make_world("postgres", monkeypatch, str(tmp_path)):
        yield w


async def test_an_update_is_not_handed_back_when_its_hand_over_finds_the_id_busy(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    url = os.environ.get("REDIS_RUNTIME_TEST_URL", "")
    if not url:
        missing_when_required("REDIS_RUNTIME_TEST_URL is not set (a disposable Redis for the stream)")
    host, _, port = url.rpartition(":")
    runs, stream, group = Runs(world, keep=True), f"hand-back-{uuid.uuid4().hex[:8]}", f"g-{uuid.uuid4().hex[:8]}"
    names, busy = await _files_wait(world, runs, 2), _busy_once(monkeypatch)
    with patch.object(runs, "handle", AsyncMock()) as saved:
        await runs.gets_the_new_content("first")
    event_type, payload = saved.await_args.args
    payload.pop("is_final_failure", None)  # the consumer sets it

    loop, arrived = asyncio.get_running_loop(), asyncio.Queue()

    async def consumed(message: StreamMessage) -> AsyncIterator[PipelineEvent]:
        """The consumer's thread; the world lives in the test's loop."""
        yield PipelineEvent(event=IndexingEvent.START_PARSING, data=PipelineEventData(tier=ParseTier.LIGHT))
        done = asyncio.get_running_loop().create_future()
        loop.call_soon_threadsafe(arrived.put_nowait, (message, done))
        await done
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE)
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE)

    def end(done: asyncio.Future[None], errors: list[Exception]) -> None:
        if errors:
            done.set_exception(errors[0])
        else:
            done.set_result(None)

    async def work() -> None:
        while True:
            message, done = await arrived.get()
            before = len(runs.raised)
            await runs.handle(message.eventType, message.payload)
            done.get_loop().call_soon_threadsafe(end, done, runs.raised[before:])

    def config(client: str, **fields: Any) -> RedisStreamsConfig:  # noqa: ANN401
        return RedisStreamsConfig(host=host, port=int(port), client_id=client, **fields)

    redis, producer = Redis(host=host, port=int(port)), RedisStreamsProducer(LOG, config("p"))
    await producer.initialize()
    sends = AsyncMock(side_effect=producer.send_event)
    monkeypatch.setattr(producer, "send_event", sends)
    consumer = IndexingRedisStreamsConsumer(
        LOG, config("c", group_id=group, topics=[stream], batch_size=10, block_ms=200, claim_min_idle_ms=30_000), producer=producer,
        fair_scheduler_config=FairSchedulerConfig(
            enabled=False, key_fields=("orgId", "connectorId"), max_buffered_messages=10, max_per_entity_messages=10))
    worker = asyncio.create_task(work())
    try:
        await consumer.start(consumed)
        assert await producer.send_event(topic=stream, event_type=event_type, payload=payload)
        async with asyncio.timeout(120):
            while not runs.during or busy or (await redis.xpending(stream, group))["pending"]:
                assert not worker.done(), worker.exception()
                await asyncio.sleep(0.1)
    finally:
        await consumer.stop()
        worker.cancel()
        await producer.cleanup()
        await redis.delete(stream)
        await redis.aclose()
    assert (sends.await_count, runs.raised) == (1, []), "the message of the save is done"
    await runs.sent_runs_are_handled()
    await _all_share_the_copy_of_the_first(world, names)
    assert len(runs.during) == 1
    assert await world.reads() == AFTER
