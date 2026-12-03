"""A deleted connector's permission epoch moves once more and then expires: no counter is kept for ever for a connector that is gone, and none reads as an older
value while a verdict saved under one could still be served."""
from __future__ import annotations

import fakeredis
import pytest

from app.services.cache import invalidation_hooks as hooks
from app.services.permissions.epochs import (
    RETIRED_TTL_S,
    RedisEpochCounters,
    connector_epoch_key,
)

ORG, CONNECTOR = "org1", "conn1"


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> fakeredis.aioredis.FakeRedis:
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setitem(hooks._epochs, "counters", RedisEpochCounters(lambda: r, namespace="ns"))
    monkeypatch.setitem(hooks._state, "invalidator", None)
    return r


async def test_a_deleted_connector_moves_its_epoch_and_lets_it_expire(redis: fakeredis.aioredis.FakeRedis) -> None:
    key = "ns:" + connector_epoch_key(ORG, CONNECTOR)
    await hooks.notify_connector_permissions_changed(CONNECTOR, ORG)
    before = int(await redis.get(key))
    assert await redis.ttl(key) == -1                 # a live connector's epoch never expires
    await hooks.notify_connector_deleted(CONNECTOR, ORG)
    assert int(await redis.get(key)) > before
    assert 0 < await redis.ttl(key) <= RETIRED_TTL_S


async def test_retiring_an_epoch_that_was_never_moved_still_starts_it_above_every_earlier_value(redis: fakeredis.aioredis.FakeRedis) -> None:
    key = "ns:" + connector_epoch_key(ORG, CONNECTOR)
    await hooks.notify_connector_deleted(CONNECTOR, ORG)
    assert int(await redis.get(key)) > 10**15 and 0 < await redis.ttl(key) <= RETIRED_TTL_S    # time-based base, as bump


async def test_a_retire_that_fails_is_counted_and_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    class Down:
        async def retire(self, keys, ttl_s) -> None:
            raise ConnectionError

    monkeypatch.setitem(hooks._epochs, "counters", Down())
    monkeypatch.setitem(hooks._state, "invalidator", None)
    monkeypatch.setitem(hooks._epoch_failures, "count", 0)
    await hooks.notify_connector_deleted(CONNECTOR, ORG)
    assert hooks.epoch_bump_failures() == 1
