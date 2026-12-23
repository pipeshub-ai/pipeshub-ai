"""The membership token on a real Redis (``REDIS_RUNTIME_TEST_URL``): the contract, an evicted key, and a Redis at its memory limit with
``noeviction`` (it still serves the read of the key but refuses every write, so the confirm must fail).

The cases that change the server's ``maxmemory`` settings run only on a disposable Redis (``COORDINATION_REDIS_DISPOSABLE=1``: the
``redis-coordination-it`` service) and put the settings back; every case removes only the keys it created."""
# ruff: noqa: ANN201
from __future__ import annotations

import os
import uuid

import pytest
import redis.asyncio as aioredis

from app.services.vector_db.membership_seq import RedisMembershipSeq
from tests.support.require_service import missing

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]


class _Provider:
    key_namespace = "mt-it:"

    def __init__(self, client: aioredis.Redis) -> None:
        self._c = client

    def get_client(self) -> aioredis.Redis:
        return self._c

    async def resolve(self) -> _Provider:
        return self


async def _delete_prefix(c: aioredis.Redis, *prefixes: str) -> None:
    for prefix in prefixes:
        keys = [k async for k in c.scan_iter(match=f"{prefix}*", count=500)]
        for i in range(0, len(keys), 500):
            await c.delete(*keys[i:i + 500])


def _url() -> str:
    url = os.environ.get("REDIS_RUNTIME_TEST_URL", "")
    if not url:
        missing("REDIS_RUNTIME_TEST_URL is not set")
    return url


@pytest.fixture
async def client():
    """The shared server as it is: the test's own keys are removed afterwards, nothing else is touched and no setting is changed."""
    c = aioredis.from_url(f"redis://{_url()}", decode_responses=True)
    yield c
    await _delete_prefix(c, "mt-it:")
    await c.aclose()


@pytest.fixture
async def disposable():
    """A Redis of the test's own, for the cases that change the server's memory limit and eviction policy (``COORDINATION_REDIS_DISPOSABLE=1``
    says this one may be). Settings are put back and the test's keys removed; a shared server is never used for them."""
    if os.environ.get("COORDINATION_REDIS_DISPOSABLE") != "1":
        missing("COORDINATION_REDIS_DISPOSABLE=1 is not set: these cases change the server's memory settings and need a disposable Redis")
    c = aioredis.from_url(f"redis://{_url()}", decode_responses=True)
    old = {k: (await c.config_get(k))[k] for k in ("maxmemory", "maxmemory-policy")}
    yield c
    await c.config_set("maxmemory", old["maxmemory"])
    await c.config_set("maxmemory-policy", old["maxmemory-policy"])
    await _delete_prefix(c, "mt-it:", "filler:", "more:", "probe")
    await c.aclose()


async def _fill(c: aioredis.Redis, prefix: str, n: int = 8000) -> bool:
    """Write until the server refuses a write (True) or n keys are in (False)."""
    blob = "x" * 2048
    for i in range(n):
        try:
            await c.set(f"{prefix}{i}", blob)
        except aioredis.ResponseError:
            return True
    return False


async def test_open_bump_confirm_on_a_real_redis(client: aioredis.Redis) -> None:
    store = RedisMembershipSeq(_Provider(client).resolve)
    vrid = uuid.uuid4().hex
    token = await store.open_token(vrid)
    assert token and await store.open_token(vrid) is None
    await store.bump([vrid, "no-such-record"])
    assert await store.confirm_token(vrid, token) is False
    assert await client.exists("mt-it:membership-token:no-such-record") == 0
    t2 = await store.open_token(vrid + "b")
    assert await store.confirm_token(vrid + "b", t2) is True
    assert 0 < await client.ttl("mt-it:membership-token:" + vrid + "b") <= 600


async def test_a_key_evicted_between_the_open_and_the_confirm_never_confirms(disposable: aioredis.Redis) -> None:
    client = disposable
    store = RedisMembershipSeq(_Provider(client).resolve)
    vrid = uuid.uuid4().hex
    token = await store.open_token(vrid)
    used = (await client.info("memory"))["used_memory"]
    await client.config_set("maxmemory-policy", "allkeys-lru")
    await client.config_set("maxmemory", str(used + 512 * 1024))
    await _fill(client, "filler:", 20000)
    assert await client.exists("mt-it:membership-token:" + vrid) == 0, "the filler did not evict the key"
    assert await store.confirm_token(vrid, token) is False
    await store.bump([vrid])
    assert await client.exists("mt-it:membership-token:" + vrid) == 0, "a bump recreated the evicted key"


async def test_a_redis_at_its_limit_with_noeviction_serves_the_read_but_refuses_the_confirm_the_bump_and_the_open(
    disposable: aioredis.Redis,
) -> None:
    client = disposable
    """The safety-critical case: a store that serves the read of the key (so a GET-only check would see the opened token) but refuses
    writes must refuse the bump (which then writes the refused mark) and the confirm (a script that declares itself a writer)."""
    store = RedisMembershipSeq(_Provider(client).resolve)
    vrid = uuid.uuid4().hex
    token = await store.open_token(vrid)
    used = (await client.info("memory"))["used_memory"]
    await client.config_set("maxmemory-policy", "noeviction")
    await client.config_set("maxmemory", str(used // 2))   # firmly over the limit, however memory moves meanwhile
    with pytest.raises(aioredis.ResponseError):
        await client.set("probe", "x")
    assert await client.get("mt-it:membership-token:" + vrid) == token, "the read must still answer the opened token"
    with pytest.raises(aioredis.ResponseError):
        await store.confirm_token(vrid, token)
    with pytest.raises(aioredis.ResponseError):
        await store.bump([vrid])
    with pytest.raises(aioredis.ResponseError):
        await store.open_token(vrid + "new")
    assert await client.get("mt-it:membership-token:" + vrid) == token, "the refused bump changed the key"
