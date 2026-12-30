"""The Redis vector store on a server over its ``maxmemory``: Redis answers every search with no matches, which must not read as "nothing is
there". A delete raises, nothing is lost, and the next try finishes once there is room, also when the index has stopped meanwhile.

Changes the server's memory limit, so it runs only on a disposable Redis (``COORDINATION_REDIS_DISPOSABLE=1``: the
``redis-coordination-it`` service) and puts the limit back."""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest

from app.services.vector_db.models import (
    CollectionConfig,
    FieldCondition,
    FilterExpression,
    VectorPoint,
)
from tests.support.redis_schema import after_the_first_search
from tests.support.require_service import missing

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.vector_db.redis.redis_vector import RedisVectorService

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]

ORG = FieldCondition(key="metadata.orgId", value="org1")
OF_A = FilterExpression(must=[ORG, FieldCondition(key="connectorIds", value="a")])
OF_A_ALONE = FilterExpression(must=[ORG, FieldCondition(key="connectorIds", value="a"), FieldCondition(key="connectorIds", values_count_lte=1)])
OWN, SHARED = 700, 20      # more than one page of a delete, and points it must leave


@pytest.fixture
async def store() -> AsyncIterator[RedisVectorService]:
    if os.environ.get("COORDINATION_REDIS_DISPOSABLE") != "1":
        missing("COORDINATION_REDIS_DISPOSABLE=1 is not set: these cases change the server's memory limit and need a disposable Redis")
    from app.services.vector_db.redis.config import RedisVectorConfig
    from app.services.vector_db.redis.redis_vector import RedisVectorService

    host, _, port = os.environ["REDIS_RUNTIME_TEST_URL"].partition(":")
    svc = await RedisVectorService.create(RedisVectorConfig(host=host, port=int(port)))
    yield svc
    await svc.disconnect()


@pytest.fixture
async def points(store: RedisVectorService) -> AsyncIterator[str]:
    name = f"over_limit_{uuid.uuid4().hex[:8]}"
    await store.create_collection(name, CollectionConfig(embedding_size=8))
    await store.upsert_points(name, [
        VectorPoint(id=f"p{i}", dense_vector=[float(i % 7), 1.0, 0, 0, 0, 0, 0, 0], payload={
            "page_content": f"text {i}", "metadata": {"orgId": "org1", "virtualRecordId": f"v{i % 50}"},
            "connectorIds": ["a"] if i < OWN else ["a", "b"], "recordGroupIds": []})
        for i in range(OWN + SHARED)
    ])
    yield name
    await store.delete_collection(name)


@asynccontextmanager
async def over_the_limit(store: RedisVectorService) -> AsyncIterator[None]:
    client = store.client
    old = (await client.config_get("maxmemory", "maxmemory-policy"))
    await client.config_set("maxmemory-policy", "noeviction")
    await client.config_set("maxmemory", (await client.info("memory"))["used_memory"] // 2)   # firmly over it, however memory moves
    try:
        yield
    finally:
        for name, value in old.items():
            await client.config_set(name, value)


@pytest.mark.parametrize("call", [
    lambda s, name: s.count_points(name, OF_A),
    lambda s, name: s.scroll(name, OF_A, limit=10),
    lambda s, name: s.delete_points(name, OF_A),
    lambda s, name: s.delete_points(name, OF_A_ALONE),
], ids=["count", "scroll", "delete", "delete of points owned alone"])
async def test_no_read_or_delete_takes_the_empty_answer_for_the_truth(
    store: RedisVectorService, points: str, call: Callable[[Any, str], Awaitable[object]],
) -> None:
    async with over_the_limit(store):
        with pytest.raises(RuntimeError, match="insufficient memory"):
            await call(store, points)
    assert await store.count_points(points, OF_A) == OWN + SHARED


async def test_a_delete_that_ran_into_the_limit_part_way_is_finished_by_the_next_one(store: RedisVectorService, points: str) -> None:
    client = store.client
    old = (await client.config_get("maxmemory"))["maxmemory"]

    async def fill_up() -> None:
        await client.config_set("maxmemory", (await client.info("memory"))["used_memory"] // 2)

    try:
        with after_the_first_search(store, fill_up) as searches, pytest.raises(RuntimeError, match="insufficient memory"):
            await store.delete_points(points, OF_A)
    finally:
        await client.config_set("maxmemory", old)
    assert len(searches) == 2      # the first page went, the search for the next one was refused
    assert await store.count_points(points, OF_A) == OWN + SHARED - 500

    await store.delete_points(points, OF_A)
    assert await store.count_points(points, OF_A) == 0


async def test_once_the_index_has_stopped_a_delete_goes_by_the_points_own_owners_and_ends(store: RedisVectorService, points: str) -> None:
    """A background scan that meets the limit stops the index for good: Redis stores every later change and indexes none, with
    any amount of room, until it restarts. The index then gives "a" points that are somebody else's by now."""
    client, idx = store.client, store._index_name(points)
    old = (await client.config_get("maxmemory"))["maxmemory"]
    for n in range(40):
        both = client.pipeline(transaction=False)      # in one go, so the scan the first one starts meets the limit
        both.execute_command("FT.ALTER", idx, "SCHEMA", "ADD", f"extra{n}", "TAG")
        both.config_set("maxmemory", "1mb")
        await both.execute(raise_on_error=False)
        await asyncio.sleep(0.2)
        await client.config_set("maxmemory", old)
        if "OOM failure" in str(await client.execute_command("FT.INFO", idx)):
            break
    else:
        pytest.fail("no scan met the limit")

    async def owners() -> dict[str, int]:
        keys = [key async for key in client.scan_iter(match=f"{points}:*", count=1000)]
        counted: dict[str, int] = {}
        for value in [await client.hget(key, "connectorIds") for key in keys]:
            counted[value.decode()] = counted.get(value.decode(), 0) + 1
        return counted

    taken = [f"p{i}" for i in range(0, 600)]
    await store.update_payload_by_ids(points, taken, {"connectorIds": ["b"]}, org_id="org1")
    await store.update_payload_by_ids(points, [f"p{i}" for i in range(OWN, OWN + SHARED)], {"connectorIds": ["b", "c"]}, org_id="org1")
    assert await store.count_points(points, OF_A) == OWN + SHARED, "the index did not stop"

    assert len((await store.scroll(points, OF_A, limit=1000)).points) == OWN - 600
    await store.delete_points(points, OF_A_ALONE)
    assert await owners() == {"b": 600, "b,c": SHARED}
    page = await store.scroll(points, OF_A, limit=10, with_payload=["metadata.virtualRecordId"])
    assert (page.points, page.next_offset) == ([], None)

    await store.delete_points(points, OF_A)
    assert await owners() == {"b": 600, "b,c": SHARED}
