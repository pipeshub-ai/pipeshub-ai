"""The Neo4j client adds no cyclic garbage of its own to a query.

Objects caught in reference cycles are freed only by a collection, and a full collection walks the whole heap. The driver itself leaves
about fifty such objects per session (its session, result, config closures and hydrated graph), whatever the caller does. Everything the
client does around a statement (retries, the session lock, timing, the graph call metrics, row decoding) must be freed by reference
counting, so a query through the client leaves no more than the same query through the bare driver.
"""
from __future__ import annotations

import gc
import os
from typing import TYPE_CHECKING

import pytest

from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.neo4j_only, pytest.mark.asyncio(loop_scope="module")]

QUERY = "MATCH (n:People {id: $id}) RETURN n LIMIT 1"
CALLS = 40


@pytest.fixture(scope="module")
async def client() -> AsyncIterator[object]:
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
    from app.utils.logger import create_logger

    uri = it_backends.endpoint("NEO4J_IT_URI")
    neo4j = Neo4jClient(uri=uri, username="neo4j", password=os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass"), database="neo4j",
                        logger=create_logger("neo4j_client_cyclic_garbage_test"))
    try:
        connected = await neo4j.connect()
    except Exception as exc:
        it_backends.unavailable("NEO4J_IT_URI", type(exc).__name__)
    if not connected:
        it_backends.unavailable("NEO4J_IT_URI", "connect() returned False")
    yield neo4j
    await neo4j.disconnect()


async def _cyclic_garbage(call: Callable[[], Awaitable[object]]) -> int:
    for _ in range(5):  # pools, caches and lazily built state, made once
        await call()
    gc.collect()
    flags = gc.get_debug()
    gc.set_debug(flags | gc.DEBUG_SAVEALL)
    try:
        for _ in range(CALLS):
            await call()
        gc.collect()
        return len(gc.garbage)
    finally:
        gc.set_debug(flags)
        gc.garbage.clear()


@pytest.mark.parametrize("metrics", ["on", "off"])
@pytest.mark.parametrize("plain", [False, True])
async def test_a_query_through_the_client_leaves_no_more_cyclic_garbage_than_the_driver(
    client: object, monkeypatch: pytest.MonkeyPatch, metrics: str, plain: bool,
) -> None:
    if metrics == "off":
        monkeypatch.setenv("GRAPH_CALL_METRICS", "off")
    else:
        monkeypatch.delenv("GRAPH_CALL_METRICS", raising=False)

    async def through_the_client() -> object:
        return await client.execute_query(QUERY, parameters={"id": "absent"}, plain=plain)

    async def through_the_driver() -> object:
        async with client.driver.session(database="neo4j") as session:
            result = await session.run(QUERY, {"id": "absent"})
            rows = await (result.values() if plain else result.data())
            await result.consume()
            return rows

    driver = await _cyclic_garbage(through_the_driver)
    ours = await _cyclic_garbage(through_the_client)
    assert driver > 0, "the driver made no cyclic garbage: the comparison no longer says anything about the client"
    assert ours <= driver, f"the client left {ours - driver} more objects in cycles than the driver over {CALLS} calls"
