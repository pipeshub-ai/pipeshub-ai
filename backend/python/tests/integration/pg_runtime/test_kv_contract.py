"""The key-value store contract, run against the Redis store (over a fake Redis) and the PostgreSQL store.

Both must give the same answers to the same calls: that is what lets ``KV_STORE_TYPE`` choose the backend without the code above
it noticing.
"""

import asyncio
import json
from unittest.mock import patch

import pytest

pytest.importorskip("fakeredis.aioredis")

from collections.abc import Callable

from app.config.key_value_store import KeyValueStore
from app.config.providers.postgres_store import PostgresKeyValueStore
from app.config.providers.redis import redis_store as redis_store_module
from app.config.providers.redis.redis_store import RedisDistributedKeyValueStore
from app.services.redis.config import RedisConnectionConfig
from app.services.redis.inprocess_provider import InProcessRedisProvider


async def _cas(store: KeyValueStore, key: str, expected: object, new: object) -> bool:
    """A compare on the decoded value, as ConfigurationService.compare_and_set_config makes it: read the value with the
    exact bytes it came from, then swap only those bytes (the store's compare-and-set takes the bytes)."""
    value, raw = await store.get_for_update(key)
    if value != expected:
        return False
    return await store.compare_and_set(key, raw, new)

SER = lambda v: json.dumps(v).encode()  # noqa: E731
DE = lambda b: json.loads(b)  # noqa: E731


@pytest.fixture(params=["redis", "postgres"])
def make_store(request, runtime, uid) -> Callable[[], object]:
    """Factory for stores that share one backend; every key is prefixed so cases do not see each other."""
    from fakeredis import FakeServer

    server = FakeServer()

    def make() -> object:
        if request.param == "postgres":
            store = PostgresKeyValueStore(SER, DE, runtime=runtime)
        else:
            provider = InProcessRedisProvider(RedisConnectionConfig(), server=server)
            with patch.object(
                redis_store_module, "get_redis_provider", return_value=provider
            ):
                store = RedisDistributedKeyValueStore(
                    SER, DE, host="x", port=1, key_prefix=f"t:{uid}:"
                )
        return store

    make.p = f"/services/connectors/c{uid}/"  # a prefix the connectors role (this login) may write in enforce mode too
    return make


async def test_round_trip(make_store) -> None:
    s, k = make_store(), make_store.p + "k"
    assert await s.create_key(k, {"n": 1}, overwrite=False) is True
    assert await s.get_key(k) == {"n": 1}
    await s.update_value(k, {"n": 2})
    assert await s.get_key(k) == {"n": 2}
    assert await s.delete_key(k) is True
    assert await s.get_key(k) is None
    assert await s.delete_key(k) is False


async def test_overwrite_false_keeps_the_first_value(make_store) -> None:
    s, k = make_store(), make_store.p + "k"
    assert await s.create_key(k, "first", overwrite=False) is True
    assert await s.create_key(k, "second", overwrite=False) is False
    assert await s.get_key(k) == "first"
    assert await s.create_key(k, "third", overwrite=True) is True
    assert await s.get_key(k) == "third"


async def test_update_of_a_missing_key_raises(make_store) -> None:
    with pytest.raises(KeyError):
        await make_store().update_value(make_store.p + "missing", 1)


async def test_ttl_expires_and_frees_the_key_for_a_new_claim(make_store) -> None:
    s, k = make_store(), make_store.p + "ttl"
    assert await s.create_key(k, "v", overwrite=False, ttl=1) is True
    assert await s.get_key(k) == "v"
    await asyncio.sleep(1.3)
    assert await s.get_key(k) is None
    assert k not in await s.get_all_keys()
    assert (
        await s.create_key(k, "w", overwrite=False, ttl=60) is True
    )  # an expired key is absent for SET NX
    assert await s.get_key(k) == "w"


async def test_update_without_ttl_drops_the_ttl(make_store) -> None:
    s, k = make_store(), make_store.p + "ttl2"
    await s.create_key(k, "v", ttl=1)
    await s.update_value(
        k, "w"
    )  # Redis SET XX without EX clears the expiry; so does the PostgreSQL store
    await asyncio.sleep(1.3)
    assert await s.get_key(k) == "w"


async def test_listing_by_directory_and_all(make_store) -> None:
    s, p = make_store(), make_store.p
    for key in (p + "d/a", p + "d/b", p + "d/sub/c", p + "other"):
        await s.create_key(key, 1)
    assert sorted(await s.list_keys_in_directory(p + "d")) == [
        p + "d/a",
        p + "d/b",
        p + "d/sub/c",
    ]
    assert sorted(await s.list_keys_in_directory(p + "d/")) == [
        p + "d/a",
        p + "d/b",
        p + "d/sub/c",
    ]
    assert {p + "other", p + "d/a"} <= set(await s.get_all_keys())


async def test_keys_with_glob_and_sql_wildcards_are_literal(make_store) -> None:
    s, p = make_store(), make_store.p
    await s.create_key(p + "w/a*b", 1)
    await s.create_key(p + "w/a%b", 1)
    await s.create_key(p + "w/axb", 1)
    assert sorted(await s.list_keys_in_directory(p + "w")) == [
        p + "w/a%b",
        p + "w/a*b",
        p + "w/axb",
    ]


async def test_a_watch_fires_for_writes_made_through_the_same_store(make_store) -> None:
    s, k = make_store(), make_store.p + "watch"
    seen = []
    wid = await s.watch_key(k, seen.append)
    await s.create_key(k, 1)
    await s.update_value(k, 2)
    await s.delete_key(k)
    await s.cancel_watch(k, wid)
    await s.create_key(k, 3)
    assert seen == [1, 2, None]


async def test_a_change_published_by_one_store_reaches_a_subscriber_of_another(
    make_store, runtime, monkeypatch
) -> None:
    from app.services.pg_runtime import listen_dsn

    if isinstance(make_store(), PostgresKeyValueStore):
        monkeypatch.setenv("PG_LISTEN_URL", __import__("os").environ["PG_CORE_URL"])
        assert listen_dsn(runtime.cfg) is not None
    a, b = make_store(), make_store()
    got = []
    handle = await a.subscribe_changes(got.append)
    assert handle is not None
    await asyncio.sleep(0.5)  # LISTEN / SUBSCRIBE in place
    got.clear()  # a reconnect clears every cache: not what is under test
    await b.publish_change(make_store.p + "changed")
    for _ in range(50):
        if make_store.p + "changed" in got:
            break
        await asyncio.sleep(0.1)
    assert make_store.p + "changed" in got
    await a.unsubscribe_changes(handle)
    await a.close()


async def test_a_failing_purge_does_not_fail_the_write(runtime, uid) -> None:
    """Expired rows are removed after the write has committed, in a transaction of their own: if that fails, the write stands."""
    from app.config.providers import postgres_store

    store = PostgresKeyValueStore(SER, DE, runtime=runtime)
    key = f"/services/connectors/purge{uid}/k"
    with patch.object(postgres_store, "_PURGE", "/* pipeshub:kv.purge */ SELECT 1/0"):
        store._last_purge = 0.0
        assert await store.create_key(key, {"v": 1}) is True
    assert await store.get_key(key) == {"v": 1}
    await store.delete_key(key)


async def test_compare_and_set_semantics(make_store) -> None:
    s, k = make_store(), make_store.p + "cas"
    assert await _cas(s, k, None, {"n": 1}) is True
    assert await _cas(s, k, None, {"n": 2}) is False  # present: not absent
    assert await _cas(s, k, {"n": 0}, {"n": 2}) is False  # stale
    assert await s.get_key(k) == {"n": 1}
    assert await _cas(s, k, {"n": 1}, {"n": 2}) is True
    assert await s.get_key(k) == {"n": 2}
    assert await _cas(s, make_store.p + "absent", {"n": 1}, {"n": 2}) is False


async def test_compare_and_set_keeps_the_expiry_and_treats_an_expired_key_as_absent(make_store) -> None:
    """A swap changes the value, not how long the key lives (Redis KEEPTTL): a key written with a TTL still expires when it
    would have, and one written without a TTL stays without."""
    s, k, lasting = make_store(), make_store.p + "cas-ttl", make_store.p + "cas-no-ttl"
    await s.create_key(k, "old", ttl=1)
    await s.create_key(lasting, "old")
    assert await _cas(s, k, "old", "new") is True
    assert await _cas(s, lasting, "old", "new") is True
    assert await s.get_key(k) == "new"
    await asyncio.sleep(1.3)
    assert await s.get_key(k) is None
    assert await s.get_key(lasting) == "new"
    await s.create_key(k, "dead", ttl=1)
    await asyncio.sleep(1.3)
    assert await _cas(s, k, "dead", "x") is False
    assert await _cas(s, k, None, "fresh") is True  # a write over an expired key carries no TTL
    await asyncio.sleep(1.3)
    assert await s.get_key(k) == "fresh"


@pytest.mark.parametrize("expected", [{"accounts": []}, None], ids=["present", "absent"])
async def test_concurrent_compare_and_set_has_exactly_one_winner(make_store, expected) -> None:
    """Eight writers that read the same value swap at once, from separate store instances, as separate processes do."""
    k = make_store.p + "cas-race"
    if expected is not None:
        await make_store().create_key(k, expected)
    writers = [make_store() for _ in range(8)]
    results = await asyncio.gather(
        *(_cas(w, k, expected, {"accounts": [i]}) for i, w in enumerate(writers))
    )
    assert results.count(True) == 1, results
    assert await make_store().get_key(k) == {"accounts": [results.index(True)]}


async def test_an_org_delete_removes_its_mcp_toolset_and_api_toolset_keys_and_no_other_orgs(make_store, uid) -> None:
    """What the org purge's KV step (``remove_org_kv``: MCP data, personal toolsets, API toolsets) leaves: none of the
    org's keys, every key of another org."""
    import logging
    from types import SimpleNamespace

    from app.agents.constants.mcp_server_constants import (
        get_mcp_instance_path,
        get_mcp_user_instance_path,
    )
    from app.agents.constants.toolset_constants import get_toolset_user_instance_path
    from app.agents.openapi.models import (
        ApiToolsetInstance,
        AuthScheme,
        AuthType,
        CompiledOperation,
    )
    from app.agents.openapi.store import ApiToolsetStore
    from app.config.configuration_service import ConfigurationService
    from app.services.messaging.kafka.handlers.entity import EntityEventService

    def api_instance(instance_id: str, org_id: str) -> ApiToolsetInstance:
        return ApiToolsetInstance(
            id=instance_id, org_id=org_id, created_by="a", name=instance_id, spec_title="T", openapi_version="3.1.0",
            spec_hash="h", base_url="https://api.acme.test", timeout_seconds=10, created_at=1, updated_at=1,
            auth_scheme=AuthScheme(name="k", type=AuthType.API_KEY, location="header", param_name="K"),
            operations=[CompiledOperation(tool_name="t", method="GET", path="/t", input_schema={})],
        )

    log = logging.getLogger("kv-org-delete")
    config = ConfigurationService(log, make_store())
    keys: dict[str, list[str]] = {}
    for org in (f"oa{uid}", f"ob{uid}"):
        mcp_org, mcp_own, tool_own, api = (f"{k}-{org}" for k in ("mcp", "mcpp", "tool", "api"))
        written = {
            get_mcp_instance_path(mcp_org): {"_id": mcp_org, "orgId": org, "scope": "org", "createdBy": "u1"},
            get_mcp_user_instance_path(org, "u1", mcp_own): {"_id": mcp_own, "orgId": org, "scope": "personal", "createdBy": "u1"},
            get_toolset_user_instance_path(org, "u1", tool_own): {"_id": tool_own, "orgId": org, "scope": "personal",
                                                                    "createdBy": "u1"},
        }
        for key, value in written.items():
            assert await config.set_config(key, value)
        await ApiToolsetStore(config).save_instance(api_instance(api, org))
        keys[org] = [*written, f"/services/api-toolsets/instances/{api}"]

    handler = object.__new__(EntityEventService)
    handler.logger, handler.app_container = log, SimpleNamespace(config_service=lambda: config)
    a = f"oa{uid}"
    await handler._remove_mcp_data("org", a)
    await handler._remove_personal_toolsets("org", a)
    await handler._remove_api_toolset_data(a)

    left = {org: [k for k in ks if await config.get_config(k, default=None, use_cache=False) is not None] for org, ks in keys.items()}
    assert left[a] == [], f"keys of the deleted org remain: {left[a]}"
    assert left[f"ob{uid}"] == keys[f"ob{uid}"], "another org's keys went"
