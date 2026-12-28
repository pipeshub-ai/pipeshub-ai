"""The limits over the lease scripts the service runs in Redis, from two processes at once. What they mean for an answer is
in test_hidden_or_missing.py and in the routes' tests, over a store the test holds itself."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from fakeredis import aioredis as fakeredis

from app.modules.dashboards import limits as module
from app.modules.dashboards.limits import (
    AGAIN_IN_THE_QUIET,
    ANSWERS_AT_ONCE,
    KEYED_AT_ONCE,
    QUIET_MINUTES,
    RUNS_A_MINUTE,
    Limits,
    LimitsUnavailable,
    OverLimit,
    Places,
)
from app.services.messaging.config import RedisConfig
from app.services.messaging.distributed_concurrency import DistributedConcurrencyManager
from app.services.redis.standalone_provider import StandaloneRedisProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
async def two(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[Limits]]:
    redis = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(StandaloneRedisProvider, "create_client", lambda *_, **__: redis)
    monkeypatch.setattr(StandaloneRedisProvider, "get_client", lambda _: redis)
    managers = [DistributedConcurrencyManager(MagicMock(), RedisConfig(host="redis", port=6379)) for _ in range(2)]
    for manager in managers:
        await manager.initialize()
    yield [Limits(manager) for manager in managers]
    for manager in managers:
        await manager.cleanup()


async def _taken(two: list[Limits], how_many: int, **said: Any) -> list[Places]:  # noqa: ANN401
    got = await asyncio.gather(*(
        two[n % 2].take("org", "person", **{"runs": 1, "keyed": False, "seconds": 8.0, **said}) for n in range(how_many)),
        return_exceptions=True)
    assert all(isinstance(g, Places | OverLimit) for g in got), got
    return [g for g in got if isinstance(g, Places)]


async def test_two_processes_count_together(two: list[Limits]) -> None:
    held = await _taken(two, 10)
    assert len(held) == ANSWERS_AT_ONCE
    assert not await _taken(two, 1)
    assert await two[0].take("org", "another", runs=1, keyed=True, seconds=3.0)
    await held[0].release()
    await held[0].release()
    assert len(await _taken(two, 3)) == 1


async def test_a_refused_request_leaves_nothing_behind(two: list[Limits]) -> None:
    held = await _taken(two, ANSWERS_AT_ONCE, keyed=True)
    assert len(held) == KEYED_AT_ONCE
    # The two that were refused for their key gave back the place they had among all.
    held += await _taken(two, ANSWERS_AT_ONCE)
    assert len(held) == ANSWERS_AT_ONCE
    for places in held:
        await places.release()
    left = RUNS_A_MINUTE - ANSWERS_AT_ONCE
    assert not await _taken(two, 1, runs=left + 1)
    assert len(await _taken(two, 1, runs=left)) == 1
    assert not await _taken(two, 1)


async def test_what_is_hushed_is_quiet_for_every_process_and_looking_does_not_prolong_it(
    two: list[Limits], monkeypatch: pytest.MonkeyPatch,
) -> None:
    minute = [1000]
    monkeypatch.setattr(module, "_minute", lambda: minute[0])
    await two[0].hush("this")
    assert [await two[1].is_quiet("this"), await two[1].is_quiet("that")] == [True, False]
    for minute[0] in range(1001, 1000 + QUIET_MINUTES):
        assert await two[0].is_quiet("this")
    minute[0] = 1000 + QUIET_MINUTES
    assert not await two[1].is_quiet("this")


async def test_more_time_and_asking_again_are_counted_together(two: list[Limits]) -> None:
    async def many(ask: Any) -> int:  # noqa: ANN401
        return sum(await asyncio.gather(*(ask(two[n % 2]) for n in range(6))))

    assert await many(lambda limits: limits.more_time("org", "person", ["one"])) == 1
    # Beside a query that had it another does not get it either, and does not lose it.
    assert not await two[0].more_time("org", "person", ["one", "two"])
    assert await two[1].more_time("org", "person", ["two"])
    assert await two[0].more_time("org", "another", ["one"])
    assert await many(lambda limits: limits.again("this")) == AGAIN_IN_THE_QUIET
    assert await two[0].again("that")


async def test_a_store_that_does_not_answer_is_no_free_place(two: list[Limits], monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any) -> bool:  # noqa: ANN401
        raise ConnectionError("no store")

    monkeypatch.setattr(DistributedConcurrencyManager, "try_acquire", down)
    with pytest.raises(LimitsUnavailable):
        await two[0].take("org", "person", runs=1, keyed=False, seconds=8.0)
    with pytest.raises(LimitsUnavailable):
        await two[0].more_time("org", "person", ["one"])
