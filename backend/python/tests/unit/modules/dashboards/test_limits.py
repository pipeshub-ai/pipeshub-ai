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
from tests.support.loop_clock import virtual_loop_time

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


class _Unsteady:
    """Leases of a store that answers each claim ``pace`` seconds after it took it, and not at all from the ``fails``-th on.
    With ``late`` a claim that is cancelled on its way is taken all the same, a little after that."""

    def __init__(self, *, pace: float = 0.0, fails: int | None = None, late: bool = False) -> None:
        self.held: set[tuple[str, str]] = set()
        self.pace, self.fails, self.late, self.asked = pace, fails, late, 0

    async def try_acquire(self, pool: str, owner: str, limit: int, seconds: float) -> bool:
        self.asked += 1
        if self.fails is not None and self.asked >= self.fails:
            raise ConnectionError("no store")
        try:
            await asyncio.sleep(self.pace / 2)
        except asyncio.CancelledError:
            for _ in range(5 * self.late):
                await asyncio.sleep(0)
            if self.late:
                self.held.add((pool, owner))
            raise
        self.held.add((pool, owner))
        await asyncio.sleep(self.pace / 2)
        return True

    async def release(self, pool: str, owner: str) -> None:
        await asyncio.sleep(0)
        self.held.discard((pool, owner))


def _nothing_goes_on() -> bool:
    """That no claim is still on its way, which could be taken after this."""
    return asyncio.all_tasks() == {asyncio.current_task()}


CLAIMS: dict[str, Any] = {
    "a place": lambda limits: limits.take("org", "person", runs=3, keyed=True, seconds=3.0),
    "more time": lambda limits: limits.more_time("org", "person", ["one", "two", "three"]),
}


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("what", CLAIMS)
async def test_a_claim_that_fails_gives_back_what_it_took(what: str, late: bool) -> None:
    """Whichever of them the store does not answer: the runs of the minute too, since none was begun."""
    whole = _Unsteady()
    assert await CLAIMS[what](Limits(whole))
    for fails in range(1, whole.asked + 1):
        store = _Unsteady(pace=0.002, fails=fails, late=late)
        with pytest.raises(LimitsUnavailable):
            await CLAIMS[what](Limits(store))
        assert not store.held, fails
        assert _nothing_goes_on(), fails


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("what", CLAIMS)
async def test_a_claim_that_is_given_up_gives_back_what_it_took(what: str, late: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whenever that is, also of one the store has taken and not yet answered."""
    virtual_loop_time(monkeypatch)
    for moment in range(1, 14):
        store = _Unsteady(pace=0.2, late=late)
        claiming = asyncio.create_task(CLAIMS[what](Limits(store)))
        await asyncio.sleep(moment * 0.05 - 0.02)
        if claiming.done():
            break
        claiming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await claiming
        assert not store.held, moment
        assert _nothing_goes_on(), moment
    assert moment > 2


async def test_a_store_that_does_not_answer_is_no_free_place(two: list[Limits], monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any) -> bool:  # noqa: ANN401
        raise ConnectionError("no store")

    monkeypatch.setattr(DistributedConcurrencyManager, "try_acquire", down)
    with pytest.raises(LimitsUnavailable):
        await two[0].take("org", "person", runs=1, keyed=False, seconds=8.0)
    with pytest.raises(LimitsUnavailable):
        await two[0].more_time("org", "person", ["one"])
