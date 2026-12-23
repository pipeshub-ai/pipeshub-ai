"""Redis cutover: events queued before lane owners existed are still found and placed where the old producers put them.

Needs REDIS_IT_HOST/REDIS_IT_PORT as the other tests/integration/messaging files do. Unique topic, removed afterwards.
"""
import logging
from collections.abc import AsyncIterator

import pytest

from app.services.messaging.lanes.assignment import (
    LaneAssignments,
    lane_map_key,
    lane_meta_key,
    read_lane_map,
)
from app.services.messaging.lanes.backlog import redis_lanes_for_key
from app.services.messaging.lanes.hash_router import stable_lane
from app.services.messaging.lanes.interface import LaneHint
from app.services.redis.config import RedisConnectionConfig
from app.services.redis.connection_provider_factory import get_redis_provider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
LOG = logging.getLogger("cutover")


def _provider(host: str, port: int):  # noqa: ANN202 - the provider interface type is internal to the factory
    return get_redis_provider(RedisConnectionConfig.from_host_port(host=host, port=port))


@pytest.fixture
async def topic(redis_available: tuple[str, int], unique_suffix: str) -> AsyncIterator[str]:
    name = f"cutover-events-{unique_suffix}"
    yield name
    host, port = redis_available
    await _provider(host, port).get_client().delete(lane_map_key(name), lane_meta_key(name))


async def test_sweep_still_sees_pre_rollout_hash_lane_events_after_lanes_grew(redis_available, topic, monkeypatch) -> None:
    """A connector published (by hash-mode producers) before the rollout has its events on stable_lane(id, 8).
    After other orgs opened lanes (laneCount 8 -> N) the sweep must still look at that lane, or it re-publishes the event."""
    host, port = redis_available
    configured = 8
    olds = [f"cutover-old-{i}" for i in range(40)]
    real = {c: stable_lane(c, configured) for c in olds}   # where the old producers put each one
    a = LaneAssignments(LOG, _provider(host, port), topic=topic, fallback_lane_count=configured)
    for i in range(12):                                  # other orgs, one connector each: lanes 8.. are opened
        await a.lane_for(f"cutover-c{i}", LaneHint(org_id=f"cutover-org{i}", connector_class="small"))
    for c in olds:                                       # first publish of the new code
        await a.lane_for(c, LaneHint(org_id="cutover-oldorg", connector_class="small"))
    assignments = await read_lane_map(_provider(host, port).get_client(), topic)
    count = a.lane_count
    assert count > configured
    streams = [f"{topic}.{n}" for n in range(count)]
    blind = [c for c in olds if f"{topic}.{real[c]}" not in redis_lanes_for_key(topic, c, streams, count, assignments)]
    assert not blind, f"{len(blind)} of {len(olds)} connectors' pre-rollout events are on a lane the sweep does not look at: {blind[:3]}"
    await a.aclose()


async def test_an_older_consumer_restart_does_not_wedge_the_lane_map(redis_available, topic) -> None:
    """An older indexing replica (re)starting runs its unconditional laneCount write (HSET laneCount <configured>). The map must still
    place new connectors afterwards (no 'lane N belongs to another org', no silent fall back to the hash lane)."""
    host, port = redis_available
    client = _provider(host, port).get_client()
    a = LaneAssignments(LOG, _provider(host, port), topic=topic, fallback_lane_count=8)
    for i in range(12):
        await a.lane_for(f"cutover-c{i}", LaneHint(org_id=f"cutover-org{i}", connector_class="small"))
    grown = int(await client.hget(lane_meta_key(topic), "laneCount"))
    assert grown > 8
    await client.hset(lane_meta_key(topic), "laneCount", 8)        # what an older write_lane_count does
    b = LaneAssignments(LOG, _provider(host, port), topic=topic, fallback_lane_count=8)
    lane = await b.lane_for("cutover-new-connector", LaneHint(org_id="cutover-new-org", connector_class="small"))   # raises: lane 8 belongs to another org
    assert lane >= 8
    await a.aclose()
    await b.aclose()
