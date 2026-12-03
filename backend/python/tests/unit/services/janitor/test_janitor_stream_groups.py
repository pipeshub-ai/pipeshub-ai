"""streamGroups: idle consumer groups with nothing pending are removed from PipesHub's own streams."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest

from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.stream_groups import StreamGroupsTask, idle_threshold_ms
from app.services.janitor.task import JanitorContext
from app.services.messaging.config import MessageBrokerType

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

S = "record-events.0"
DAY_MS = 24 * 3600 * 1000


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


def _ctx(*, now_ms: int, cursor: dict[str, Any] | None = None, dry_run: bool = False) -> JanitorContext:
    state = TaskState()
    return JanitorContext(
        app_container=None, graph_provider=None, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=MagicMock(), task=MagicMock(dry_run=dry_run), cursor=cursor or {},
        attempts=AttemptLedger(state, now_ms=now_ms), now_ms=now_ms, logger=MagicMock(),
    )


def _task(redis: Any, streams: list[str] | None = None, broker: MessageBrokerType = MessageBrokerType.REDIS,  # noqa: ANN401
          pg_queue: Any = None, idle_ms: int = 14 * DAY_MS) -> StreamGroupsTask:  # noqa: ANN401
    async def client(_ctx: JanitorContext) -> Any:  # noqa: ANN401
        return redis

    return StreamGroupsTask(
        broker=lambda: broker, redis=client, streams=lambda: streams or [S], pg_queue=lambda: pg_queue,
        idle_ms=lambda: idle_ms,
    )


async def _read_and_ack(redis: Any, group: str, n: int = 2) -> None:  # noqa: ANN401
    ids = [await redis.xadd(S, {"v": str(i)}) for i in range(n)]
    await redis.xgroup_create(S, group, id="0")
    await redis.xreadgroup(group, "c1", {S: ">"}, count=n)
    for i in ids:
        await redis.xack(S, group, i)
    await redis.xgroup_delconsumer(S, group, "c1")


async def _groups(redis: Any) -> set[str]:  # noqa: ANN401
    return {g["name"] for g in await redis.xinfo_groups(S)}


async def test_group_without_consumers_waits_the_threshold_from_first_seen(redis) -> None:
    await _read_and_ack(redis, "retired")
    task = _task(redis)
    first = await task.run_batch(_ctx(now_ms=DAY_MS))
    assert first.deleted == 0 and first.cursor == {"firstSeen": {f"{S}|retired": DAY_MS}}
    early = await task.run_batch(_ctx(now_ms=10 * DAY_MS, cursor=first.cursor))
    assert early.deleted == 0 and "retired" in await _groups(redis)
    late = await task.run_batch(_ctx(now_ms=15 * DAY_MS, cursor=early.cursor))
    assert late.deleted == 1 and "retired" not in await _groups(redis)
    assert late.cursor == {"firstSeen": {}}
    again = await task.run_batch(_ctx(now_ms=16 * DAY_MS, cursor=late.cursor))
    assert again.deleted == 0


async def test_group_with_pending_entries_is_never_removed(redis) -> None:
    await redis.xadd(S, {"v": "1"})
    await redis.xgroup_create(S, "crashed", id="0")
    await redis.xreadgroup("crashed", "c1", {S: ">"}, count=1)
    result = await _task(redis, idle_ms=0).run_batch(_ctx(now_ms=100 * DAY_MS))
    assert result.deleted == 0 and "crashed" in await _groups(redis)


async def test_group_whose_consumers_are_all_idle_past_the_threshold_is_removed(redis) -> None:
    await redis.xadd(S, {"v": "1"})
    await redis.xgroup_create(S, "stale", id="0")
    await redis.xreadgroup("stale", "c1", {S: ">"}, count=1)
    await redis.xack(S, "stale", (await redis.xrange(S))[0][0])
    result = await _task(redis, idle_ms=0).run_batch(_ctx(now_ms=0))
    assert result.deleted == 1 and "stale" not in await _groups(redis)


async def test_group_with_unread_entries_is_kept(redis) -> None:
    # Its reader may be down: removing the group would lose what it has not read yet.
    await _read_and_ack(redis, "behind")
    await redis.xadd(S, {"v": "late"})
    result = await _task(redis).run_batch(_ctx(now_ms=20 * DAY_MS, cursor={"firstSeen": {f"{S}|behind": 0}}))
    assert result.deleted == 0 and "behind" in await _groups(redis)


async def test_group_whose_backlog_redis_cannot_tell_is_kept(redis) -> None:
    await _read_and_ack(redis, "unknown")
    groups = await redis.xinfo_groups(S)
    redis.xinfo_groups = AsyncMock(return_value=[{**g, "lag": None} for g in groups])
    result = await _task(redis).run_batch(_ctx(now_ms=20 * DAY_MS, cursor={"firstSeen": {f"{S}|unknown": 0}}))
    assert result.deleted == 0 and "unknown" in await _groups(redis)


async def test_group_that_never_read_is_left_to_the_trimmer(redis) -> None:
    await redis.xadd(S, {"v": "1"})
    await redis.xgroup_create(S, "measuring", id="0")
    result = await _task(redis).run_batch(_ctx(now_ms=100 * DAY_MS, cursor={"firstSeen": {f"{S}|measuring": 0}}))
    assert result.deleted == 0 and "measuring" in await _groups(redis)


@pytest.mark.parametrize("consumers", [0, 1])
async def test_group_created_at_the_tip_that_never_read_is_kept(redis, consumers) -> None:
    """Created at ``$``, its last id is the stream's tip, not 0-0, and its lag is 0: only ``entries-read`` says it read nothing."""
    await redis.xadd(S, {"v": "1"})
    await redis.xgroup_create(S, "never", id="$")
    tip = (await redis.xinfo_stream(S))["last-generated-id"]
    group = {"name": "never", "consumers": consumers, "pending": 0, "last-delivered-id": tip,
             "entries-read": None, "lag": 0}
    redis.xinfo_groups = AsyncMock(return_value=[group])
    redis.xinfo_consumers = AsyncMock(return_value=[{"name": "c1", "idle": 100 * DAY_MS}])
    redis.xgroup_destroy = AsyncMock()
    result = await _task(redis).run_batch(_ctx(now_ms=100 * DAY_MS, cursor={"firstSeen": {f"{S}|never": 0}}))
    assert result.deleted == 0
    redis.xgroup_destroy.assert_not_called()


async def test_group_with_a_recently_active_consumer_is_kept(redis) -> None:
    await redis.xadd(S, {"v": "1"})
    await redis.xgroup_create(S, "live", id="0")
    await redis.xreadgroup("live", "c1", {S: ">"}, count=1)
    await redis.xack(S, "live", (await redis.xrange(S))[0][0])
    result = await _task(redis).run_batch(_ctx(now_ms=100 * DAY_MS))
    assert result.deleted == 0 and "live" in await _groups(redis)


async def test_dry_run_never_destroys(redis) -> None:
    await _read_and_ack(redis, "retired")
    redis.xgroup_destroy = AsyncMock()
    result = await _task(redis).run_batch(_ctx(now_ms=20 * DAY_MS, cursor={"firstSeen": {f"{S}|retired": 0}}, dry_run=True))
    assert result.deleted == 1
    redis.xgroup_destroy.assert_not_called()
    assert result.cursor == {"firstSeen": {f"{S}|retired": 0}}


async def test_streams_outside_the_list_are_not_looked_at(redis) -> None:
    await _read_and_ack(redis, "collector")
    result = await _task(redis, streams=["audit.0"]).run_batch(_ctx(now_ms=20 * DAY_MS, cursor={"firstSeen": {f"{S}|collector": 0}}))
    assert result.processed == 0 and "collector" in await _groups(redis)


async def test_pg_queue_sweeps_durable_groups() -> None:
    queue = MagicMock(sweep_durable=AsyncMock(return_value=[("record-events", "old")]))
    task = _task(None, broker=MessageBrokerType.POSTGRES, pg_queue=queue)
    result = await task.run_batch(_ctx(now_ms=0, dry_run=True))
    assert result.deleted == 1
    queue.sweep_durable.assert_awaited_once_with(14 * 24 * 3600.0, dry_run=True)


async def test_without_redis_nothing_runs() -> None:
    result = await _task(None).run_batch(_ctx(now_ms=0))
    assert result.processed == 0 and result.deleted == 0


def test_idle_threshold_env_override() -> None:
    assert idle_threshold_ms({}) == 14 * DAY_MS
    assert idle_threshold_ms({"JANITOR_STREAM_GROUP_IDLE_SECONDS": "60"}) == 60_000
