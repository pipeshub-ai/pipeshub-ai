"""Redis lane map lifecycle of a deleted connector: its entry stays (state deleted), a late event goes to the same lane, a
recreated connector (new id) gets a lane of its own and does not take the old row. Uses Redis database 13 (these tests' own)."""
from __future__ import annotations

import importlib
import logging
import os
import uuid
from typing import TYPE_CHECKING

import pytest

from app.services.messaging.config import MessageBrokerType, RedisStreamsConfig
from app.services.messaging.lanes.assignment import read_lane_map
from app.services.messaging.lanes.lifecycle import free_lane_of_deleted_connector

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

LOG = logging.getLogger("recev-lanes")
TOPIC = "record-events"


@pytest.fixture
async def redis_world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, object]]:
    from redis.asyncio import Redis

    url = os.environ.get("REDIS_RUNTIME_TEST_URL")
    if not url:
        pytest.skip("REDIS_RUNTIME_TEST_URL is not set")
    host, port = url.rsplit(":", 1)
    monkeypatch.setattr(importlib.import_module("app.services.messaging.lanes.assignment"), "_shared", {})
    monkeypatch.setenv("FAIR_SCHEDULING_LANED_TOPICS", TOPIC)
    monkeypatch.setenv("FAIR_SCHEDULING_LANE_COUNT", "8")
    monkeypatch.setenv("FAIR_SCHEDULING_LANE_ASSIGNMENT", "assigned")
    from app.services.messaging.messaging_factory import MessagingFactory

    cfg = RedisStreamsConfig(host=host, port=int(port), db=13, topics=[TOPIC], group_id="recev-lanes", client_id="recev-lanes")
    producer = MessagingFactory.create_producer(LOG, cfg, MessageBrokerType.REDIS)
    await producer.initialize()
    client = Redis(host=host, port=int(port), db=13, decode_responses=True)
    yield producer, client
    await producer.cleanup()
    for k in [k async for k in client.scan_iter("*")]:  # database 13 holds only these tests' keys
        await client.delete(k)
    await client.aclose()


async def _lane_of_last_event(client, before: dict[str, int]) -> str:
    after = {k: await client.xlen(k) async for k in client.scan_iter("record-events*") if await client.type(k) == "stream"}
    grown = [k for k, n in after.items() if n > before.get(k, 0)]
    assert len(grown) == 1, (before, after)
    return grown[0]


async def _streams(client) -> dict[str, int]:
    return {k: await client.xlen(k) async for k in client.scan_iter("record-events*") if await client.type(k) == "stream"}


async def test_deleted_connector_keeps_its_lane_row_for_late_events_and_a_recreated_connector_gets_its_own(redis_world) -> None:
    producer, client = redis_world
    org, old, new = "recev-org", f"recev-{uuid.uuid4().hex[:6]}-old", f"recev-{uuid.uuid4().hex[:6]}-new"

    async def send(connector: str, record: str, event: str = "updateRecord") -> str:
        before = await _streams(client)
        await producer.send_event(TOPIC, event, {"recordId": record, "orgId": org, "connectorId": connector}, key=record)
        return await _lane_of_last_event(client, before)

    lane_old = await send(old, "recev-r1")
    assert (await send(old, "recev-r2")) == lane_old
    freed = await free_lane_of_deleted_connector(LOG, old)  # None; the call is best effort
    entries = await read_lane_map(client, TOPIC)
    print("case 5 lane row of the deleted connector:", entries[old])
    assert old in entries, "the entry must stay for good"
    assert not entries[old].is_live, entries[old]
    # a late event of the deleted connector still goes to the same lane (and not to a new one)
    assert (await send(old, "recev-r3", "deleteRecord")) in (lane_old, "record-events-priority")
    assert (await send(old, "recev-r4", "newRecord")) == lane_old
    # a connector recreated under a new id gets its own entry; the old row is untouched
    lane_new = await send(new, "recev-r1")
    entries2 = await read_lane_map(client, TOPIC)
    assert new in entries2 and entries2[new].is_live
    assert entries2[old] == entries[old]
    print(f"case 5 old lane {lane_old}, recreated connector's lane {lane_new}")
    assert freed is None
