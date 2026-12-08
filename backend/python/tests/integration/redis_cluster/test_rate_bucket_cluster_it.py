"""The rate bucket script on a real Redis Cluster: both keys of a bucket are in one slot (a script that touched two slots
fails with CROSSSLOT), and a node that lost its script cache reloads it."""

from __future__ import annotations

import pytest

from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.fleet_redis import FleetRedis
from app.services.llm_gateway.rate_bucket import (
    BucketKey,
    RateLimits,
    RedisEngine,
    _args,
)
from app.services.redis.connection_provider_factory import get_redis_provider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def engine(redis_cluster_available, unique_suffix):  # noqa: ANN201
    provider = get_redis_provider(redis_cluster_available, mode="cluster")
    yield RedisEngine(FleetRedis(provider.get_client, f"pipeshub:rate-bucket-it-{unique_suffix}")), provider


async def test_script_runs_on_one_slot(engine) -> None:
    """ADMIT, MEMBERS and LEAVE answer on a real cluster (no CROSSSLOT), and the two keys share a slot."""
    eng, provider = engine
    key = BucketKey("c1")
    state_key, member_key = eng.keys(key)
    assert provider.key_slot(state_key) == provider.key_slot(member_key)
    limits = RateLimits(rpm=600)
    assert (await eng.call(key, _args("ADMIT", limits, member="a", cost_r=1))).code == ops.OK
    assert (await eng.call(key, _args("MEMBERS", limits, member="a"))).head == (1, 1)
    await eng.call(key, _args("LEAVE", limits, member="a"))


async def test_noscript_on_the_owning_node_reloads(engine) -> None:
    """the script cache of the node that owns the slot is flushed; the next call reloads the script and answers."""
    eng, provider = engine
    key = BucketKey("c2")
    limits = RateLimits(rpm=600)
    assert (await eng.call(key, _args("ADMIT", limits, member="a", cost_r=1))).code == ops.OK
    client = provider.get_client()
    for node in client.get_nodes():
        await node.execute_command("SCRIPT", "FLUSH")
    assert (await eng.call(key, _args("ADMIT", limits, member="a", cost_r=1))).code in (ops.OK, ops.BUSY)


async def test_negative_untagged_keys_are_crossslot(engine) -> None:
    """control: the same script over two keys without the hash tag is refused for spanning two slots.

    redis-py's cluster client refuses it before sending ("all keys must map to the same key slot");
    a client that sends it gets the server's CROSSSLOT.
    """
    from app.services.llm_gateway.rate_bucket_lua import RATE_BUCKET_LUA

    _, provider = engine
    client = provider.get_client()
    with pytest.raises(Exception, match="CROSSSLOT|same key slot"):
        await client.eval(RATE_BUCKET_LUA, 2, "plain-state-key-a", "plain-member-key-b", "MEMBERS", *["0"] * 15)
