"""AccessibleRecordsCache: key schema, read-through, single-flight, TTL and the
guarantee that a broken Redis can never fail or stall a search."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.cache.accessible_records_cache import (
    AccessibleRecordsCache,
    AccessibleRecordsInvalidator,
    _ttl_from_env,
)
from app.services.cache.interface import NoopAccessibleRecordsCache
from app.services.redis.config import RedisConnectionConfig
from app.services.redis.loop_clients import LoopBoundClients
from app.services.redis.standalone_provider import StandaloneRedisProvider
from harness_core.testing.virtual_time import run_on_virtual_time
from tests.support.loop_topology import on_loop, redis_tcp_server, worker_loop

ORG = "org-1"
KB = "kb-1"
CONNECTOR = "conn-1"
USER = "user-1"


class _FakePipeline:
    """Matches redis-py: queueing is synchronous, only ``execute()`` is
    awaited, and it is used as an async context manager."""

    def __init__(self, redis: "FakeRedis") -> None:
        self._redis = redis
        self._ops: list[tuple] = []

    def delete(self, key):
        self._ops.append(("delete", key))
        return self

    def incr(self, key: str) -> "_FakePipeline":
        self._ops.append(("incr", key))
        return self

    def set(self, key, value, ex=None, nx=False) -> "_FakePipeline":
        self._ops.append(("set", key, value, ex, nx))
        return self

    def expire(self, key: str, ttl: int) -> "_FakePipeline":
        self._ops.append(("expire", key, ttl))
        return self

    async def execute(self):
        return [await getattr(self._redis, op)(*args) for op, *args in self._ops]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None


class FakeRedis:
    """In-memory stand-in for the handful of commands the cache uses."""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.expires: dict[str, int] = {}
        self.calls: list[tuple] = []

    def pipeline(self, transaction=False):
        self.calls.append(("pipeline",))
        return _FakePipeline(self)

    async def get(self, key):
        self.calls.append(("get", key))
        return self.strings.get(key)

    async def set(self, key, value, ex=None, nx=False):
        self.calls.append(("set", key, ex))
        if nx and key in self.strings:
            return None
        self.strings[key] = value
        if ex is not None:
            self.expires[key] = ex
        return True

    async def hget(self, key, field):
        self.calls.append(("hget", key, field))
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key, field, value):
        self.calls.append(("hset", key, field))
        self.hashes.setdefault(key, {})[field] = value
        return 1

    async def expire(self, key, ttl):
        self.calls.append(("expire", key, ttl))
        self.expires[key] = ttl
        return True

    async def incr(self, key: str) -> int:
        self.calls.append(("incr", key))
        value = int(self.strings.get(key) or 0) + 1
        self.strings[key] = str(value)
        return value

    # The server clock `seeded_incr`'s script seeds a missing counter from; each seed reads a later time.
    clock_us = 1_700_000_000_000_000
    # run_id:master_replid; a restart or a promotion changes it.
    identity = "run-1:repl-1"

    async def eval(self, script, numkeys, key, by) -> list:
        """`seeded_incr`'s script (the only one the cache runs): seed a missing key from the clock, INCRBY, and return
        the server identity with the value."""
        self.calls.append(("eval", key, by))
        if key not in self.strings:
            FakeRedis.clock_us += 1_000_000
            self.strings[key] = str(FakeRedis.clock_us)
        self.strings[key] = str(int(self.strings[key]) + int(by))
        return [self.identity, int(self.strings[key])]

    async def hdel(self, key: str, *fields: str) -> int:
        self.calls.append(("hdel", key, *fields))
        bucket = self.hashes.get(key, {})
        removed = sum(1 for f in fields if bucket.pop(f, None) is not None)
        if key in self.hashes and not bucket:
            del self.hashes[key]
        return removed

    async def delete(self, *keys):
        self.calls.append(("delete", *keys))
        removed = 0
        for key in keys:
            removed += 1 if self.strings.pop(key, None) is not None else 0
            removed += 1 if self.hashes.pop(key, None) is not None else 0
            self.expires.pop(key, None)
        return removed

    async def ping(self):
        return True

    async def aclose(self):
        return None


class BrokenRedis(FakeRedis):
    async def get(self, key):
        raise ConnectionError("redis down")

    async def set(self, key, value, ex=None, nx=False):
        raise ConnectionError("redis down")

    async def hget(self, key, field):
        raise ConnectionError("redis down")

    async def hset(self, key, field, value):
        raise ConnectionError("redis down")

    async def delete(self, *keys):
        raise ConnectionError("redis down")

    def pipeline(self, transaction=False):
        raise ConnectionError("redis down")

    async def eval(self, script, numkeys, key, by) -> list:
        raise ConnectionError("redis down")


def _cache(redis=None, ttl=300, enabled=True) -> AccessibleRecordsCache:
    return AccessibleRecordsCache(MagicMock(), redis if redis is not None else FakeRedis(), ttl, enabled)


def _loader(value, counter=None):
    async def load():
        if counter is not None:
            counter.append(1)
        return value
    return load


class TestKeySchema:
    def test_keys_are_namespaced_and_org_scoped(self) -> None:
        cache = _cache()
        assert cache._kb_key(ORG, KB) == f"pipeshub:accessible_records:v1:kb:{ORG}:{KB}"
        assert cache._app_connector_key(ORG, CONNECTOR) == f"pipeshub:accessible_records:v1:capp:{ORG}:{CONNECTOR}"
        assert cache._user_connector_key(ORG, CONNECTOR) == f"pipeshub:accessible_records:v1:cusr:{ORG}:{CONNECTOR}"

    def test_key_classes_do_not_collide(self) -> None:
        cache = _cache()
        keys = {
            cache._kb_key(ORG, "x"),
            cache._app_connector_key(ORG, "x"),
            cache._user_connector_key(ORG, "x"),
        }
        assert len(keys) == 3

    def test_orgs_are_isolated(self) -> None:
        cache = _cache()
        assert cache._kb_key("org-a", KB) != cache._kb_key("org-b", KB)


class TestLargeLists:
    """One person's list over the limit is computed each time: it would hold tens of megabytes per person."""

    async def test_one_persons_large_list_is_not_stored(self, monkeypatch) -> None:
        monkeypatch.setattr(AccessibleRecordsCache, "MAX_CACHED_PER_PERSON", 3)
        cache = _cache(FakeRedis())
        calls: list = []
        large = {f"vr-{i}": f"rec-{i}" for i in range(4)}
        for _ in range(2):
            assert await cache.get_or_compute_user_connector(ORG, KB, "u1", _loader(large, calls)) == large
        assert len(calls) == 2
        assert await cache.peek_user_connector(ORG, KB, "u1") is None

    async def test_a_list_at_the_limit_and_a_shared_map_are_stored(self, monkeypatch) -> None:
        monkeypatch.setattr(AccessibleRecordsCache, "MAX_CACHED_PER_PERSON", 3)
        cache = _cache(FakeRedis())
        calls: list = []
        at_limit = {f"vr-{i}": f"rec-{i}" for i in range(3)}
        large = {f"vr-{i}": f"rec-{i}" for i in range(4)}
        for _ in range(2):
            await cache.get_or_compute_user_connector(ORG, KB, "u1", _loader(at_limit, calls))
            # One copy serves the whole org, and uncached it would queue every search behind one another.
            await cache.get_or_compute_kb(ORG, KB, _loader(large, calls))
        assert len(calls) == 2


class TestReadThrough:
    async def test_miss_then_hit(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        calls: list = []
        value = {"vr-1": "rec-1"}

        assert await cache.get_or_compute_kb(ORG, KB, _loader(value, calls)) == value
        assert await cache.get_or_compute_kb(ORG, KB, _loader(value, calls)) == value
        assert len(calls) == 1, "second call must be served from Redis"

    async def test_value_is_stored_with_ttl(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis, ttl=123)
        await cache.get_or_compute_kb(ORG, KB, _loader({"vr-1": "rec-1"}))
        assert redis.expires[cache._kb_key(ORG, KB)] == 123

    async def test_empty_map_is_cached(self) -> None:
        """A user with no access must not re-run the traversal on every search."""
        redis = FakeRedis()
        cache = _cache(redis)
        calls: list = []

        assert await cache.get_or_compute_kb(ORG, KB, _loader({}, calls)) == {}
        assert await cache.get_or_compute_kb(ORG, KB, _loader({}, calls)) == {}
        assert len(calls) == 1

    async def test_app_connector_entry_is_user_independent(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        calls: list = []
        value = {"vr-1": "rec-1"}

        await cache.get_or_compute_app_connector(ORG, CONNECTOR, _loader(value, calls))
        await cache.get_or_compute_app_connector(ORG, CONNECTOR, _loader(value, calls))
        assert len(calls) == 1

    async def test_user_connector_entries_are_per_user(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        a = {"vr-a": "rec-a"}
        b = {"vr-b": "rec-b"}

        assert await cache.get_or_compute_user_connector(ORG, CONNECTOR, "user-a", _loader(a)) == a
        assert await cache.get_or_compute_user_connector(ORG, CONNECTOR, "user-b", _loader(b)) == b
        # One hash, one field per user.
        assert set(redis.hashes[cache._user_connector_key(ORG, CONNECTOR)]) == {"user-a", "user-b"}

    async def test_corrupt_payload_is_treated_as_a_miss(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        redis.strings[cache._kb_key(ORG, KB)] = "not-json"

        assert await cache.get_or_compute_kb(ORG, KB, _loader({"vr-1": "rec-1"})) == {"vr-1": "rec-1"}


class TestHashFreshness:
    async def test_stale_field_is_recomputed(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis, ttl=60)
        key = cache._user_connector_key(ORG, CONNECTOR)
        redis.hashes[key] = {
            USER: json.dumps({"t": int(time.time()) - 3600, "m": {"old": "value"}})
        }

        out = await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({"new": "value"}))

        assert out == {"new": "value"}

    async def test_fresh_field_is_served(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis, ttl=60)
        key = cache._user_connector_key(ORG, CONNECTOR)
        redis.hashes[key] = {USER: json.dumps({"t": int(time.time()), "m": {"cached": "hit"}})}
        calls: list = []

        out = await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({}, calls))

        assert out == {"cached": "hit"}
        assert not calls

    async def test_envelope_without_timestamp_is_a_miss(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        redis.hashes[cache._user_connector_key(ORG, CONNECTOR)] = {USER: json.dumps({"m": {"a": "b"}})}

        assert await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({"x": "y"})) == {"x": "y"}

    async def test_write_refreshes_the_hash_key_ttl(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis, ttl=77)
        await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({"a": "b"}))
        assert redis.expires[cache._user_connector_key(ORG, CONNECTOR)] == 77


class TestSingleFlight:
    async def test_concurrent_misses_run_the_loader_once(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        calls: list = []

        async def slow_loader():
            calls.append(1)
            await asyncio.sleep(0.02)
            return {"vr-1": "rec-1"}

        results = await asyncio.gather(
            *[cache.get_or_compute_kb(ORG, KB, slow_loader) for _ in range(10)]
        )

        assert all(r == {"vr-1": "rec-1"} for r in results)
        assert len(calls) == 1

    async def test_distinct_keys_are_not_serialized(self) -> None:
        cache = _cache(FakeRedis())
        started: list = []

        def make(key_id):
            async def load():
                started.append(key_id)
                await asyncio.sleep(0.02)
                return {key_id: "rec"}
            return load

        await asyncio.gather(
            cache.get_or_compute_kb(ORG, "kb-a", make("a")),
            cache.get_or_compute_kb(ORG, "kb-b", make("b")),
        )
        assert set(started) == {"a", "b"}

    async def test_lock_table_never_grows(self) -> None:
        """The stripe array is fixed at construction, so no key count grows it."""
        cache = _cache(FakeRedis())
        before = len(cache._lock_stripes.get())
        for i in range(400):
            await cache.get_or_compute_kb(ORG, f"kb-{i}", _loader({}))
        assert len(cache._lock_stripes.get()) == before == cache.LOCK_STRIPES

    async def test_lock_table_bounded_while_every_lock_is_held(self) -> None:
        """The case the old per-key table failed.

        Trimming could only remove *unlocked* entries, so with every lock held
        a new distinct key was inserted anyway and the table grew past its
        bound. Striping cannot: the array is allocated once.
        """
        cache = _cache(FakeRedis())
        held = list(cache._lock_stripes.get())
        for lock in held:
            await lock.acquire()
        try:
            assert len(cache._lock_stripes.get()) == cache.LOCK_STRIPES
            # Distinct keys that would each have wanted their own lock.
            for i in range(50):
                cache._lock_for(f"brand-new-key-{i}")
            assert len(cache._lock_stripes.get()) == cache.LOCK_STRIPES
        finally:
            for lock in held:
                lock.release()

    async def test_same_key_maps_to_one_stripe_and_is_stable(self) -> None:
        cache = _cache(FakeRedis())
        assert cache._lock_for("kb:x") is cache._lock_for("kb:x")
        # Stable across instances: crc32, not the per-process hash seed.
        other = _cache(FakeRedis())
        assert cache._lock_stripes.get().index(cache._lock_for("kb:x")) == (
            other._lock_stripes.get().index(other._lock_for("kb:x"))
        )


class TestOutageCost:
    """One Redis outage must cost one timeout per call, not three.

    `enabled` is only consulted on entry, so a failed first read used to leave
    the method free to issue a second read and a write -- three waits of
    OP_TIMEOUT_SECONDS each on a single search.
    """

    class DeadRedis:
        def __init__(self) -> None:
            self.ops: list[str] = []

        async def _fail(self, name: str) -> None:
            self.ops.append(name)
            raise ConnectionError("connection refused")

        async def get(self, *a, **k) -> None:
            await self._fail("get")

        async def set(self, *a, **k) -> None:
            await self._fail("set")

        async def hget(self, *a, **k) -> None:
            await self._fail("hget")

        async def hset(self, *a, **k) -> None:
            await self._fail("hset")

        async def expire(self, *a, **k) -> None:
            await self._fail("expire")

        async def delete(self, *a, **k) -> None:
            await self._fail("delete")

        def pipeline(self, transaction=False):
            self.ops.append("pipeline")
            raise ConnectionError("connection refused")

    async def test_one_redis_op_per_call_when_down(self) -> None:
        dead = self.DeadRedis()
        cache = _cache(dead)
        result = await cache.get_or_compute_kb(ORG, "kb-1", _loader({"v": "r"}))

        assert result == {"v": "r"}, "caller must still get correct data"
        assert dead.ops == ["get"], (
            f"expected a single Redis attempt, got {dead.ops} — a failed read "
            f"must short-circuit instead of re-reading and writing"
        )

    async def test_breaker_still_skips_redis_on_later_calls(self) -> None:
        dead = self.DeadRedis()
        cache = _cache(dead)
        await cache.get_or_compute_kb(ORG, "kb-1", _loader({"v": "r"}))
        before = len(dead.ops)
        for _ in range(5):
            await cache.get_or_compute_kb(ORG, "kb-1", _loader({"v": "r"}))
        assert len(dead.ops) == before, "backoff should skip Redis entirely"

    async def test_write_is_skipped_when_the_locked_read_trips_the_breaker(self) -> None:
        """Healthy on entry, dead by the time the loader returns."""
        dead = self.DeadRedis()
        cache = _cache(dead)
        assert cache.enabled
        result = await cache.get_or_compute_kb(ORG, "kb-2", _loader({"a": "b"}))
        assert result == {"a": "b"}
        assert "set" not in dead.ops, f"write attempted after breaker tripped: {dead.ops}"


class TestKillSwitch:
    async def test_disabled_cache_always_calls_the_loader(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis, enabled=False)
        calls: list = []

        await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"}, calls))
        await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"}, calls))

        assert len(calls) == 2
        assert not redis.calls, "a disabled cache must not touch Redis at all"

    async def test_create_honours_the_env_kill_switch(self, monkeypatch) -> None:
        monkeypatch.setenv(AccessibleRecordsCache.ENV_ENABLED, "off")
        config = MagicMock()
        config.get_redis_config = AsyncMock()

        cache = await AccessibleRecordsCache.create(MagicMock(), config)

        assert cache.enabled is False
        config.get_redis_config.assert_not_called()

    async def test_create_survives_an_unreachable_redis(self, monkeypatch) -> None:
        monkeypatch.delenv(AccessibleRecordsCache.ENV_ENABLED, raising=False)
        config = MagicMock()
        config.get_redis_config = AsyncMock(side_effect=RuntimeError("no redis config"))

        cache = await AccessibleRecordsCache.create(MagicMock(), config)

        assert cache.enabled is False
        assert await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"})) == {"a": "b"}

    async def test_disabled_create_returns_the_noop_cache(self, monkeypatch) -> None:
        """The disabled path has nothing to do with Redis, so it returns the
        storage-neutral no-op implementation rather than an
        ``AccessibleRecordsCache`` holding a ``None`` client."""
        monkeypatch.setenv(AccessibleRecordsCache.ENV_ENABLED, "off")
        cache = await AccessibleRecordsCache.create(MagicMock(), MagicMock())
        assert isinstance(cache, NoopAccessibleRecordsCache)
        assert cache.enabled is False
        assert await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"})) == {"a": "b"}

    def test_ttl_env_override(self, monkeypatch) -> None:
        monkeypatch.setenv(AccessibleRecordsCache.ENV_TTL, "45")
        assert _ttl_from_env(AccessibleRecordsCache.DEFAULT_TTL_SECONDS) == 45

    def test_invalid_ttl_env_falls_back(self, monkeypatch) -> None:
        monkeypatch.setenv(AccessibleRecordsCache.ENV_TTL, "soon")
        assert (
            _ttl_from_env(AccessibleRecordsCache.DEFAULT_TTL_SECONDS)
            == AccessibleRecordsCache.DEFAULT_TTL_SECONDS
        )

    async def test_create_closes_the_client_when_ping_fails(self, monkeypatch) -> None:
        """`create_client()` hands out a caller-owned client -- a failed
        setup ping must not leak that connection."""
        monkeypatch.delenv(AccessibleRecordsCache.ENV_ENABLED, raising=False)
        config = MagicMock()
        config.get_redis_config = AsyncMock(
            return_value=MagicMock(host="localhost", port=6379, password=None, db=0)
        )
        client = AsyncMock()
        client.ping = AsyncMock(side_effect=ConnectionError("down"))

        with patch.object(StandaloneRedisProvider, "create_client", lambda self, *a, **k: client):
            cache = await AccessibleRecordsCache.create(MagicMock(), config)

        assert isinstance(cache, NoopAccessibleRecordsCache)
        client.aclose.assert_awaited_once()

    async def test_create_never_raises_when_the_invalidation_bus_cannot_be_set_up(self, monkeypatch) -> None:
        """With REDIS_MODE=postgres a failure building the NOTIFY bus must give no cache, not an exception, and release the client."""
        monkeypatch.delenv(AccessibleRecordsCache.ENV_ENABLED, raising=False)
        config = MagicMock()
        config.get_redis_config = AsyncMock(
            return_value=MagicMock(host="localhost", port=6379, password=None, db=0)
        )
        client = AsyncMock()
        client.ping = AsyncMock()

        with (
            patch.object(StandaloneRedisProvider, "create_client", lambda self, *a, **k: client),
            patch("app.services.cache.accessible_records_cache.uses_pg_state", return_value=True),
            patch("app.services.cache.accessible_records_cache.PgCacheBus", side_effect=RuntimeError("no config")),
        ):
            cache = await AccessibleRecordsCache.create(MagicMock(), config)

        assert isinstance(cache, NoopAccessibleRecordsCache)
        client.aclose.assert_awaited_once()

    async def test_create_picks_up_redis_key_namespace(self, monkeypatch) -> None:
        """REDIS_KEY_NAMESPACE is read from the provider `create()`
        builds and applied by the key builders -- never as a client-level
        prefix."""
        monkeypatch.delenv(AccessibleRecordsCache.ENV_ENABLED, raising=False)
        monkeypatch.setenv("REDIS_KEY_NAMESPACE", "tenant-a")
        config = MagicMock()
        config.get_redis_config = AsyncMock(
            return_value=MagicMock(host="localhost", port=6379, password=None, db=0)
        )
        client = AsyncMock()
        client.ping = AsyncMock()

        with patch.object(StandaloneRedisProvider, "create_client", lambda self, *a, **k: client):
            cache = await AccessibleRecordsCache.create(MagicMock(), config)

        assert cache.enabled is True
        assert cache._kb_key(ORG, KB) == f"tenant-a:{AccessibleRecordsCache.KEY_PREFIX}:kb:{ORG}:{KB}"


class TestRedisDown:
    async def test_read_failure_falls_through_to_the_loader(self) -> None:
        cache = _cache(BrokenRedis())
        assert await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"})) == {"a": "b"}

    async def test_failure_trips_the_backoff(self) -> None:
        redis = BrokenRedis()
        cache = _cache(redis)

        await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"}))
        assert cache.enabled is False

        redis.calls.clear()
        assert await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"})) == {"a": "b"}
        assert not redis.calls, "while down, Redis must not be contacted at all"

    async def test_backoff_expires(self) -> None:
        cache = _cache(BrokenRedis())
        await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"}))
        assert cache.enabled is False

        cache._down_until = 0.0
        assert cache.enabled is True

    async def test_invalidation_failure_is_swallowed(self) -> None:
        cache = _cache(BrokenRedis())
        await cache.invalidate_kb(ORG, KB)
        await cache.invalidate_connector(ORG, CONNECTOR)

    async def test_loader_exceptions_propagate_unchanged(self) -> None:
        cache = _cache(FakeRedis())

        async def failing():
            raise RuntimeError("graph exploded")

        with pytest.raises(RuntimeError, match="graph exploded"):
            await cache.get_or_compute_kb(ORG, KB, failing)


class TestInvalidation:
    async def test_invalidate_kb_drops_only_that_kb(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        await cache.get_or_compute_kb(ORG, "kb-a", _loader({"a": "1"}))
        await cache.get_or_compute_kb(ORG, "kb-b", _loader({"b": "2"}))

        await cache.invalidate_kb(ORG, "kb-a")

        assert cache._kb_key(ORG, "kb-a") not in redis.strings
        assert cache._kb_key(ORG, "kb-b") in redis.strings

    async def test_invalidate_connector_drops_both_shapes(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        await cache.get_or_compute_app_connector(ORG, CONNECTOR, _loader({"a": "1"}))
        await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({"b": "2"}))

        await cache.invalidate_connector(ORG, CONNECTOR)

        assert cache._app_connector_key(ORG, CONNECTOR) not in redis.strings
        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes

    async def test_invalidate_connector_drops_every_app_level_key_shape_an_earlier_version_wrote(self) -> None:
        """A worker of an earlier version may still read its own app-level key while this one runs: invalidation deletes every shape."""
        redis = FakeRedis()
        cache = _cache(redis)
        # as the earlier releases wrote them, spelled out so a wrong helper is caught
        prefix = "pipeshub:accessible_records:v1"
        keys = [f"{prefix}:capp:{ORG}:{CONNECTOR}", f"{prefix}:capp:m:{ORG}:{CONNECTOR}", f"{prefix}:capp:c:{ORG}:{CONNECTOR}"]
        for key in keys:
            await redis.set(key, "{}")

        await cache.invalidate_connector(ORG, CONNECTOR)

        assert not any(key in redis.strings for key in keys)

    async def test_a_deleted_connector_leaves_no_key_without_a_ttl(self) -> None:
        main, maps = FakeRedis(), FakeRedis()
        cache = AccessibleRecordsCache(MagicMock(), maps, 300, True, epoch_client=main)
        await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({"b": "2"}))
        epoch_key = cache._connector_epoch_key(ORG, CONNECTOR)
        before = main.strings[epoch_key]

        await cache.forget_connector(ORG, CONNECTOR)

        assert cache._user_connector_key(ORG, CONNECTOR) not in maps.hashes
        assert int(main.strings[epoch_key]) > int(before)  # bumped first: a fill in flight is rejected
        assert main.expires[epoch_key] == 300
        assert all(k in m.expires for m in (main, maps) for k in (*m.strings, *m.hashes))

    async def test_one_delete_clears_every_user_of_a_connector(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        for i in range(5):
            await cache.get_or_compute_user_connector(ORG, CONNECTOR, f"user-{i}", _loader({"a": "1"}))

        await cache.invalidate_connector(ORG, CONNECTOR)

        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes

    async def test_invalidation_is_a_noop_when_disabled(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis, enabled=False)
        await cache.invalidate_kb(ORG, KB)
        assert not redis.calls


class TestPermissionChangeDropsEveryAffectedUser:
    """Through the invalidator, against the real key layout: every user of the
    connector loses their entry, and nothing in another org or connector does."""

    async def test_removal_clears_the_connectors_users_and_nothing_else(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        for user in ("user-a", "user-b"):
            await cache.get_or_compute_user_connector(ORG, CONNECTOR, user, _loader({"v": "r"}))
        await cache.get_or_compute_user_connector(ORG, "conn-other", "user-a", _loader({"v": "r"}))
        await cache.get_or_compute_user_connector("org-2", CONNECTOR, "user-z", _loader({"v": "r"}))
        await cache.get_or_compute_kb(ORG, KB, _loader({"k": "r"}))
        other_org_epoch = redis.strings.get(cache._connector_epoch_key("org-2", CONNECTOR))
        invalidator = AccessibleRecordsInvalidator(MagicMock(), cache, MagicMock())
        invalidator.PERMISSION_CHANGE_SETTLE_SECONDS = 0.01

        await invalidator.on_connector_permissions_changed(CONNECTOR, ORG)

        loads: list[int] = []
        for user in ("user-a", "user-b"):
            assert await cache.get_or_compute_user_connector(
                ORG, CONNECTOR, user, _loader({}, loads)
            ) == {}
        assert len(loads) == 2
        assert cache._user_connector_key(ORG, "conn-other") in redis.hashes
        assert cache._user_connector_key("org-2", CONNECTOR) in redis.hashes
        assert cache._kb_key(ORG, KB) in redis.strings
        assert redis.strings.get(cache._connector_epoch_key("org-2", CONNECTOR)) == other_org_epoch
        await asyncio.sleep(0.05)
        assert cache._user_connector_key("org-2", CONNECTOR) in redis.hashes



class TestRecordIndexedAfterItsSync:
    """The sync's delete runs when the sync completes; indexing finishes later.
    A search in between cached the list without the record, and it stayed out
    of search until the entry expired."""

    async def test_it_is_searchable_once_indexing_finishes(self) -> None:
        cache = _cache(FakeRedis())
        invalidator = AccessibleRecordsInvalidator(MagicMock(), cache, MagicMock())
        invalidator.RECORD_INDEXED_SETTLE_SECONDS = 0.01
        await invalidator.on_connector_sync_completed(CONNECTOR, ORG)
        assert await cache.get_or_compute_user_connector(
            ORG, CONNECTOR, USER, _loader({})
        ) == {}

        await invalidator.on_record_indexed(
            connector_name="DRIVE", connector_id=CONNECTOR, org_id=ORG
        )

        assert await cache.get_or_compute_user_connector(
            ORG, CONNECTOR, USER, _loader({"vr-1": "rec-1"})
        ) == {"vr-1": "rec-1"}
        await asyncio.sleep(0.05)


def _held_loader(value: dict[str, str]) -> tuple:
    """A loader that has read the graph and is still running until released."""
    started, release = asyncio.Event(), asyncio.Event()

    async def load() -> dict[str, str]:
        started.set()
        await release.wait()
        return value

    return load, started, release


def _settling_invalidator(cache: AccessibleRecordsCache, settle: float) -> AccessibleRecordsInvalidator:
    invalidator = AccessibleRecordsInvalidator(MagicMock(), cache, MagicMock())
    invalidator.PERMISSION_CHANGE_SETTLE_SECONDS = settle
    return invalidator


class TestFillFromBeforeAChangeIsNeverWritten:
    """A fill that read the graph before a permission change used to write its
    map once it finished, and if that was after the deletes the revoked access
    came back for the full TTL. The connector epoch rejects it however slow."""

    async def test_fill_held_open_past_the_settle_is_not_written(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        invalidator = _settling_invalidator(cache, 0.01)
        load, started, release = _held_loader({"old": "r"})
        fill = asyncio.create_task(cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, load))
        await started.wait()

        await invalidator.on_connector_permissions_changed(CONNECTOR, ORG)
        await asyncio.sleep(0.05)
        release.set()

        assert await fill == {"old": "r"}, "the search itself is still answered"
        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes

    async def test_a_failed_epoch_bump_still_drops_the_maps_and_retries(self) -> None:
        # The main Redis (epochs) is down while the cache Redis (maps) is up: the maps must still go, or other workers keep
        # serving the map from before the change, and the bump must be retried.
        class _MainDown(FakeRedis):
            async def eval(self, script, numkeys, key, by) -> list:
                raise ConnectionError("main redis down")

        main, maps = _MainDown(), FakeRedis()
        cache = AccessibleRecordsCache(MagicMock(), maps, 300, True, epoch_client=main)
        maps.hashes[cache._user_connector_key(ORG, CONNECTOR)] = {USER: "{}"}
        maps.strings[cache._app_connector_key(ORG, CONNECTOR)] = "{}"

        await cache.invalidate_connector(ORG, CONNECTOR)

        assert cache._user_connector_key(ORG, CONNECTOR) not in maps.hashes
        assert cache._app_connector_key(ORG, CONNECTOR) not in maps.strings
        assert cache._connector_epoch_key(ORG, CONNECTOR) in cache._pending_deletes  # the bump is retried

    async def test_epochs_live_on_the_main_redis_and_survive_a_flush_of_the_cache_redis(self) -> None:
        # The cache Redis may evict anything; only the maps live there. The epoch that rejects a fill from before a
        # change stays on the main Redis, so losing every map is a miss, never a stale write.
        main, maps = FakeRedis(), FakeRedis()
        cache = AccessibleRecordsCache(MagicMock(), maps, 300, True, epoch_client=main)
        epoch_key = cache._connector_epoch_key(ORG, CONNECTOR)
        load, started, release = _held_loader({"old": "r"})
        fill = asyncio.create_task(cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, load))
        await started.wait()

        await cache.invalidate_connector(ORG, CONNECTOR)
        maps.strings.clear()
        maps.hashes.clear()  # the cache Redis is flushed (or evicts everything)
        release.set()

        assert await fill == {"old": "r"}
        assert cache._user_connector_key(ORG, CONNECTOR) not in maps.hashes
        assert epoch_key in main.strings and epoch_key not in maps.strings

    async def test_an_epoch_restored_to_an_older_value_still_rejects_an_earlier_fill(self) -> None:
        # A restore from a snapshot (or a failover that dropped the bump) takes the epoch back to the value the fill
        # read; it comes with a restart or a promotion, so the server identity is new and the fill does not write.
        redis = FakeRedis()
        cache = _cache(redis)
        epoch_key = cache._connector_epoch_key(ORG, CONNECTOR)
        load, started, release = _held_loader({"old": "r"})
        fill = asyncio.create_task(cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, load))
        await started.wait()
        read_value = redis.strings[epoch_key]

        await cache.invalidate_connector(ORG, CONNECTOR)
        redis.strings[epoch_key] = read_value  # restored to what the fill read
        redis.identity = "run-2:repl-1"  # the restore restarted the server
        release.set()

        assert await fill == {"old": "r"}
        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes

    async def test_an_epoch_lost_on_the_main_redis_still_rejects_an_earlier_fill(self) -> None:
        # A failover or restore can lose an epoch between a change's bump and a fill's write. A missing epoch counts
        # as changed, and a bump after the loss seeds above every earlier value.
        redis = FakeRedis()
        cache = _cache(redis)
        epoch_key = cache._connector_epoch_key(ORG, CONNECTOR)
        load, started, release = _held_loader({"old": "r"})
        fill = asyncio.create_task(cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, load))
        await started.wait()

        await cache.invalidate_connector(ORG, CONNECTOR)
        redis.strings.pop(epoch_key)  # lost
        release.set()

        assert await fill == {"old": "r"}
        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes

    async def test_second_change_just_before_the_settle_fires(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        invalidator = _settling_invalidator(cache, 0.05)
        await invalidator.on_connector_permissions_changed(CONNECTOR, ORG)
        load, started, release = _held_loader({"old": "r"})
        fill = asyncio.create_task(cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, load))
        await started.wait()
        await asyncio.sleep(0.04)

        await invalidator.on_connector_permissions_changed(CONNECTOR, ORG)
        release.set()
        await fill

        # Rejected by the epoch, not saved by a delete still to come.
        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes
        await asyncio.sleep(0.15)
        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes
        assert invalidator._settling == {}

    async def test_app_level_fill_is_rejected_too(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        load, started, release = _held_loader({"old": "r"})
        fill = asyncio.create_task(cache.get_or_compute_app_connector(ORG, CONNECTOR, load))
        await started.wait()

        await cache.mark_connector_changed(ORG, CONNECTOR)
        release.set()
        await fill

        assert cache._app_connector_key(ORG, CONNECTOR) not in redis.strings

    async def test_change_between_check_and_write_removes_the_write(self) -> None:
        cache: AccessibleRecordsCache

        class _ChangeDuringWrite(FakeRedis):
            async def hset(self, key: str, field: str, value: str) -> int:
                await self.incr(cache._connector_epoch_key(ORG, CONNECTOR))
                return await super().hset(key, field, value)

        redis = _ChangeDuringWrite()
        cache = _cache(redis)

        await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({"old": "r"}))

        assert redis.hashes.get(cache._user_connector_key(ORG, CONNECTOR), {}).get(USER) is None

    async def test_an_unreadable_epoch_skips_the_write_not_the_search(self) -> None:
        # Epochs are read only through `seeded_incr` (EVAL); map reads keep working.
        class _EpochDown(FakeRedis):
            async def eval(self, script, numkeys, key, by) -> list:
                raise ConnectionError("redis down")

        redis = _EpochDown()
        cache = _cache(redis)

        assert await cache.get_or_compute_user_connector(
            ORG, CONNECTOR, USER, _loader({"v": "r"})
        ) == {"v": "r"}
        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes
        assert cache.enabled is False

    async def test_an_epoch_unreadable_at_the_write_check_skips_the_write(self) -> None:
        class _EpochDownAfterFirstRead(FakeRedis):
            reads = 0

            async def eval(self, script, numkeys, key, by) -> list:
                self.reads += 1
                if self.reads > 1:
                    raise ConnectionError("redis down")
                return await super().eval(script, numkeys, key, by)

        redis = _EpochDownAfterFirstRead()
        cache = _cache(redis)

        assert await cache.get_or_compute_user_connector(
            ORG, CONNECTOR, USER, _loader({"v": "r"})
        ) == {"v": "r"}
        assert cache._user_connector_key(ORG, CONNECTOR) not in redis.hashes

    async def test_an_unchanged_epoch_still_caches(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        await cache.invalidate_connector(ORG, CONNECTOR)
        loads: list[int] = []

        for _ in range(2):
            await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({"v": "r"}, loads))

        assert len(loads) == 1

    async def test_the_epoch_is_bumped_never_deleted(self) -> None:
        redis = FakeRedis()
        cache = _cache(redis)
        epoch = cache._connector_epoch_key(ORG, CONNECTOR)

        await cache.invalidate_connector(ORG, CONNECTOR)
        first = int(redis.strings[epoch])
        await cache.invalidate_connector(ORG, CONNECTOR)

        assert int(redis.strings[epoch]) == first + 1
        assert epoch not in redis.expires  # on the main Redis with no TTL: nothing evicts it


class TestCrossSlotSafety:
    """Regression test for R5: `invalidate_connector` deletes two keys
    (`capp:` and `cusr:`) that land in different Redis Cluster hash slots
    for the same org/connector. `FakeClusterRedis` enforces the CROSSSLOT
    rule `fakeredis` does not, so this fails if `_delete` regresses back to
    a single multi-key `DEL`."""

    async def test_invalidate_connector_survives_cross_slot_keys(self) -> None:
        from tests.support.fake_cluster_redis import FakeClusterRedis

        fake = FakeClusterRedis()
        cache = _cache(fake)
        await cache.get_or_compute_app_connector(ORG, CONNECTOR, _loader({"a": "1"}))
        await cache.get_or_compute_user_connector(ORG, CONNECTOR, USER, _loader({"b": "2"}))

        # Must not raise ClusterCrossSlotError even though the two keys
        # (`capp:`/`cusr:`) land in different hash slots.
        await cache.invalidate_connector(ORG, CONNECTOR)

        assert await fake.get(cache._app_connector_key(ORG, CONNECTOR)) is None
        assert await fake.hget(cache._user_connector_key(ORG, CONNECTOR), USER) is None


class TestClose:
    async def test_close_disables_and_releases(self) -> None:
        redis = FakeRedis()
        redis.aclose = AsyncMock()
        cache = _cache(redis)

        await cache.close()

        assert cache.enabled is False
        redis.aclose.assert_awaited_once()

    async def test_close_is_idempotent(self) -> None:
        cache = _cache(FakeRedis())
        await cache.close()
        await cache.close()


class _FlakyPipelineRedis(FakeRedis):
    """Deletes fail ``failures`` times, then work: a Redis that comes back."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures

    def pipeline(self, transaction: bool = False) -> _FakePipeline:
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("redis down")
        return super().pipeline(transaction)


class _UnresponsiveRedis(FakeRedis):
    """Deletes hang for the client's socket timeout and fail, until it answers again."""

    def __init__(self) -> None:
        super().__init__()
        self.responsive = False

    def pipeline(self, transaction: bool = False) -> _FakePipeline:
        if self.responsive:
            return super().pipeline(transaction)
        redis = self

        class _HangingPipeline(_FakePipeline):
            async def execute(self) -> list:
                await asyncio.sleep(AccessibleRecordsCache.OP_TIMEOUT_SECONDS)
                raise TimeoutError("redis did not answer")

        return _HangingPipeline(redis)


async def _wait_for(condition, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0.01)


class TestFailedInvalidationIsNotDropped:
    """A failed delete used to be logged once and forgotten, and the breaker it
    tripped then skipped every other invalidation for 30s without a word. The
    cached list kept serving until its TTL ran out."""

    async def test_a_failed_delete_is_retried_until_it_lands(self, monkeypatch) -> None:
        monkeypatch.setattr(
            AccessibleRecordsCache, "INVALIDATION_RETRY_DELAYS_SECONDS", (0.01,), raising=False
        )
        redis = _FlakyPipelineRedis(failures=2)
        cache = _cache(redis)
        await cache.get_or_compute_kb(ORG, KB, _loader({"v": "r"}))

        await cache.invalidate_kb(ORG, KB)

        await _wait_for(lambda: cache._kb_key(ORG, KB) not in redis.strings)
        assert cache._pending_deletes == {}
        await cache.close()

    def test_an_open_breaker_queues_the_delete_without_waiting(self, monkeypatch) -> None:
        """A dead Redis must cost the indexing handler nothing per record: with
        the breaker open the delete is handed to the retry and the call
        returns at once, and the retry still drops the key once Redis is back."""
        monkeypatch.setattr(
            AccessibleRecordsCache, "INVALIDATION_RETRY_DELAYS_SECONDS", (0.01,), raising=False
        )

        async def main() -> None:
            redis = _UnresponsiveRedis()
            cache = _cache(redis)
            await cache.get_or_compute_kb(ORG, KB, _loader({"v": "r"}))
            cache._down_until = time.monotonic() + AccessibleRecordsCache.DOWN_BACKOFF_SECONDS

            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.gather(*(cache.invalidate_kb(ORG, KB) for _ in range(20)))
            # The hung delete is OP_TIMEOUT_SECONDS on this clock; awaiting even one inline shows here exactly.
            assert loop.time() - started < AccessibleRecordsCache.OP_TIMEOUT_SECONDS / 4
            assert len(cache._retry_tasks) == 1, "concurrent invalidations must share one retry"
            redis.responsive = True
            await _wait_for(lambda: cache._kb_key(ORG, KB) not in redis.strings, timeout=10.0)
            await cache.close()

        run_on_virtual_time(main)

    async def test_retrying_stops_once_the_entries_have_expired(self, monkeypatch) -> None:
        monkeypatch.setattr(
            AccessibleRecordsCache, "INVALIDATION_RETRY_DELAYS_SECONDS", (0.01,), raising=False
        )
        logger = MagicMock()
        cache = AccessibleRecordsCache(logger, BrokenRedis(), 0, True)

        await cache.invalidate_kb(ORG, KB)

        [task] = list(cache._retry_tasks.values())
        await asyncio.wait_for(task, 2.0)
        assert cache._pending_deletes == {}
        assert "Gave up" in logger.error.call_args.args[0]


class TestRetryAcrossWorkerRestarts:
    """Stopping the consumer cancels every task on its worker loop, including a
    retry that still has keys to drop. The next worker loop must pick those
    keys up rather than leave the old list cached until its TTL runs out."""

    async def test_keys_left_by_a_cancelled_retry_are_dropped_from_the_next_loop(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            AccessibleRecordsCache, "INVALIDATION_RETRY_DELAYS_SECONDS", (0.05,), raising=False
        )
        redis = _FlakyPipelineRedis(failures=1)
        cache = _cache(redis)
        stranded = cache._kb_key(ORG, KB)
        await cache.get_or_compute_kb(ORG, KB, _loader({"v": "r"}))
        await cache.get_or_compute_kb(ORG, "kb-2", _loader({"v": "r"}))

        await cache.invalidate_kb(ORG, KB)
        deadline = cache._pending_deletes[stranded]
        [task] = list(cache._retry_tasks.values())
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        # Redis is back and the breaker has closed by the time the new loop runs,
        # so its next invalidation succeeds inline rather than queueing.
        cache._down_until = 0.0

        with worker_loop() as worker:
            await on_loop(worker, cache.invalidate_kb(ORG, "kb-2"))
            assert cache._pending_deletes.get(stranded) == deadline, "its deadline was moved"
            await _wait_for(lambda: stranded not in redis.strings)
            await cache.close()

    async def test_a_finished_retry_frees_its_loop_slot(self) -> None:
        cache = _cache(BrokenRedis())
        await cache.invalidate_kb(ORG, KB)
        [task] = list(cache._retry_tasks.values())

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert cache._retry_tasks == {}

    async def test_requeueing_a_pending_key_moves_its_deadline_later(self) -> None:
        """A second invalidation is for a newer change, and an entry written
        after the first one can live a full TTL from now, so the retry must
        not give up on the first change's deadline."""
        cache = _cache(BrokenRedis())
        key = cache._kb_key(ORG, KB)
        await cache.invalidate_kb(ORG, KB)
        first = cache._pending_deletes[key]
        await asyncio.sleep(0.01)

        await cache.invalidate_kb(ORG, KB)

        assert cache._pending_deletes[key] > first
        assert len(cache._retry_tasks) == 1
        await cache.close()


class TestInvalidationFromTheIndexingWorkerLoop:
    """The indexing service builds the cache on its main loop and invalidates
    from the consumer's worker loop (sink_orchestrator -> notify_record_indexed).
    One shared client made that delete fail with "Future attached to a different
    loop" in the scheduled integration runs."""

    async def test_the_delete_lands(self, monkeypatch) -> None:
        monkeypatch.delenv(AccessibleRecordsCache.ENV_ENABLED, raising=False)
        with redis_tcp_server() as (host, port), worker_loop() as worker:
            config = MagicMock()
            config.get_redis_config = AsyncMock(
                return_value=SimpleNamespace(host=host, port=port, password=None, db=0, tls=False)
            )
            logger = MagicMock()
            cache = await AccessibleRecordsCache.create(logger, config)
            # Seeded from outside: the fake server answers a GET miss in RESP3,
            # which redis-py's RESP2 parser rejects.
            inspect = StandaloneRedisProvider(RedisConnectionConfig.from_host_port(host, port))
            key = cache._kb_key(ORG, KB)
            try:
                assert cache.enabled
                await inspect.get_client().set(key, json.dumps({"v": "r"}))

                await on_loop(worker, cache.invalidate_kb(ORG, KB))

                warnings = [str(call) for call in logger.warning.call_args_list]
                assert not any("different loop" in w for w in warnings), warnings
                assert await inspect.get_client().exists(key) == 0
            finally:
                await cache.close()
                await inspect.close()


class _LoopRecordingRedis(FakeRedis):
    def __init__(self) -> None:
        super().__init__()
        self.closed_on: asyncio.AbstractEventLoop | None = None

    async def aclose(self) -> None:
        self.closed_on = asyncio.get_running_loop()


def _per_loop_cache() -> tuple[AccessibleRecordsCache, list[_LoopRecordingRedis]]:
    built: list[_LoopRecordingRedis] = []

    def factory() -> _LoopRecordingRedis:
        built.append(_LoopRecordingRedis())
        return built[-1]

    return AccessibleRecordsCache(MagicMock(), LoopBoundClients(factory), 300, True), built


class TestPerLoopState:
    """One cache is shared by the server loop and every consumer's worker loop."""

    def test_each_loop_gets_its_own_client_and_lock_stripes(self) -> None:
        cache, built = _per_loop_cache()

        async def use() -> tuple[object, asyncio.Lock]:
            await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"}))
            return cache._client(), cache._lock_for("kb:x")

        a, b = asyncio.new_event_loop(), asyncio.new_event_loop()
        try:
            client_a, stripe_a = a.run_until_complete(use())
            client_b, stripe_b = b.run_until_complete(use())
        finally:
            a.close()
            b.close()

        assert client_a is not client_b
        assert stripe_a is not stripe_b
        assert built == [client_a, client_b]
        assert all(client.calls for client in built)
        assert all(client.closed_on is None for client in built)

    def test_a_stripe_contended_on_one_loop_still_works_on_another(self) -> None:
        """A Lock binds to its first waiter's loop; with one stripe array shared by every loop,
        the second loop's contended miss raised "bound to a different event loop"."""
        cache = _cache(FakeRedis())
        calls: list = []

        async def slow_loader() -> dict[str, str]:
            calls.append(1)
            await asyncio.sleep(0.01)
            return {"vr-1": "rec-1"}

        async def contended_miss() -> None:
            await cache.invalidate_kb(ORG, KB)
            await asyncio.gather(*[cache.get_or_compute_kb(ORG, KB, slow_loader) for _ in range(3)])

        a, b = asyncio.new_event_loop(), asyncio.new_event_loop()
        try:
            a.run_until_complete(contended_miss())
            b.run_until_complete(contended_miss())
        finally:
            a.close()
            b.close()

        # Single-flight holds within each loop.
        assert len(calls) == 2

    def test_close_closes_each_loop_client_on_its_owning_loop(self) -> None:
        cache, _ = _per_loop_cache()

        async def current() -> _LoopRecordingRedis:
            return cache._client()

        owner = asyncio.new_event_loop()
        thread = threading.Thread(target=owner.run_forever, daemon=True)
        thread.start()
        here = asyncio.new_event_loop()
        try:
            remote = asyncio.run_coroutine_threadsafe(current(), owner).result(timeout=5)
            mine = here.run_until_complete(current())

            here.run_until_complete(cache.close())

            assert (remote.closed_on, mine.closed_on) == (owner, here)
            assert cache.enabled is False
        finally:
            owner.call_soon_threadsafe(owner.stop)
            thread.join(timeout=5)
            owner.close()
            here.close()

    async def test_create_keeps_the_pinged_client_for_its_loop(self, monkeypatch) -> None:
        monkeypatch.delenv(AccessibleRecordsCache.ENV_ENABLED, raising=False)
        config = MagicMock()
        config.get_redis_config = AsyncMock(
            return_value=MagicMock(host="localhost", port=6379, password=None, db=0)
        )
        built: list[FakeRedis] = []

        def create_client(self, *a, **k) -> FakeRedis:
            built.append(FakeRedis())
            return built[-1]

        with patch.object(StandaloneRedisProvider, "create_client", create_client):
            cache = await AccessibleRecordsCache.create(MagicMock(), config)
            await cache.get_or_compute_kb(ORG, KB, _loader({"a": "b"}))

        assert len(built) == 1
        assert ("get", cache._kb_key(ORG, KB)) in built[0].calls
