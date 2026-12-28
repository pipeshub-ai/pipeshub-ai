"""Unit tests for app.config.configuration_service.ConfigurationService."""

import asyncio
import contextlib
import json
import logging
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigConflict,
    ConfigurationService,
)
from app.config.constants.service import config_node_constants
from tests.support.log_capture import assert_text_free

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TEST_SECRET_KEY = "test-secret-key-for-unit-tests"


def _build_service(store=None, kv_store_type="etcd", extra_env=None):
    """Construct a ConfigurationService with mocked internals.

    We must patch several things that happen during __init__:
    - os.getenv("SECRET_KEY") must return a value
    - EncryptionService.get_instance must be safe
    - _start_watch must be a no-op (avoids background threads)
    """
    if store is None:
        store = AsyncMock()

    with (
        patch("app.config.configuration_service.os.getenv") as mock_getenv,
        patch(
            "app.config.configuration_service.EncryptionService.get_instance"
        ) as mock_enc,
    ):
        mock_getenv.side_effect = lambda key, default=None: {
            "SECRET_KEY": _TEST_SECRET_KEY,
            "KV_STORE_TYPE": kv_store_type,
            **(extra_env or {}),
        }.get(key, default)
        mock_enc.return_value = MagicMock()

        # Import here so patches are active during class-body evaluation
        from app.config.configuration_service import ConfigurationService

        with patch.object(ConfigurationService, "_start_watch"):
            svc = ConfigurationService(
                logger=logging.getLogger("test-config"),
                key_value_store=store,
            )

    return svc


# =========================================================================
# get_config
# =========================================================================
class TestGetConfig:
    """Tests for ConfigurationService.get_config."""

    @pytest.mark.asyncio
    async def test_cache_hit_returns_cached_value(self):
        store = AsyncMock()
        svc = _build_service(store)
        svc.cache["/some/key"] = {"cached": True}

        result = await svc.get_config("/some/key", use_cache=True)

        assert result == {"cached": True}
        store.get_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_cache_miss_fetches_from_store(self):
        store = AsyncMock()
        store.get_key = AsyncMock(return_value={"from": "store"})
        svc = _build_service(store)

        result = await svc.get_config("/some/key")

        assert result == {"from": "store"}
        store.get_key.assert_awaited_once_with("/some/key")
        # Value should now be cached
        assert svc.cache["/some/key"] == {"from": "store"}

    @pytest.mark.asyncio
    async def test_use_cache_false_bypasses_cache(self):
        store = AsyncMock()
        store.get_key = AsyncMock(return_value="fresh")
        svc = _build_service(store)
        svc.cache["/k"] = "stale"

        result = await svc.get_config("/k", use_cache=False)

        assert result == "fresh"
        store.get_key.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_max_age_rereads_a_cached_value_older_than_the_bound(self) -> None:
        """The invalidation subscription can die silently: a key that is acted on bounds its staleness."""
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=["first", "second"])
        svc = _build_service(store)
        clock = [1000.0]

        with patch("app.config.configuration_service.time.monotonic", side_effect=lambda: clock[0]):
            assert await svc.get_config("/k", use_cache=True, max_age_seconds=30) == "first"
            clock[0] += 29
            assert await svc.get_config("/k", use_cache=True, max_age_seconds=30) == "first"
            assert store.get_key.await_count == 1
            clock[0] += 2
            assert await svc.get_config("/k", use_cache=True, max_age_seconds=30) == "second"
            assert store.get_key.await_count == 2
            # The re-read restarts the clock; a caller without a bound still takes the cached value.
            clock[0] += 29
            assert await svc.get_config("/k", use_cache=True, max_age_seconds=30) == "second"
            clock[0] += 1000
            assert await svc.get_config("/k", use_cache=True) == "second"

    @pytest.mark.asyncio
    async def test_max_age_with_a_dropped_invalidation_is_seen_within_the_bound(self) -> None:
        """Control for the bound: with no bound a stale value stays for ever."""
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=["flag-off", "flag-on"])
        svc = _build_service(store)
        clock = [0.0]

        with patch("app.config.configuration_service.time.monotonic", side_effect=lambda: clock[0]):
            await svc.get_config("/settings", use_cache=True, max_age_seconds=30)
            clock[0] = 31.0
            assert await svc.get_config("/settings", use_cache=True, max_age_seconds=30) == "flag-on"

        store.get_key = AsyncMock(side_effect=["flag-off", "flag-on"])
        unbounded = _build_service(store)
        await unbounded.get_config("/settings", use_cache=True)
        assert await unbounded.get_config("/settings", use_cache=True) == "flag-off"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["/services/platform/settings", "org-1/services/platform/settings"])
    async def test_cached_labs_settings_are_read_again_after_a_minute_with_no_bound_asked(self, key: str) -> None:
        """The chat path reads the Labs flags from the cache; a lost invalidation must not keep a flag flipped for ever."""
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=["flag-off", "flag-on"])
        svc = _build_service(store)
        clock = [0.0]

        with patch("app.config.configuration_service.time.monotonic", side_effect=lambda: clock[0]):
            assert await svc.get_config(key, use_cache=True) == "flag-off"
            clock[0] = 59.0
            assert await svc.get_config(key, use_cache=True) == "flag-off"
            clock[0] = 61.0
            assert await svc.get_config(key, use_cache=True) == "flag-on"

    @pytest.mark.asyncio
    async def test_an_invalidation_drops_the_entry_at_once(self) -> None:
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=["old", "new"])
        svc = _build_service(store)
        await svc.get_config("/k", use_cache=True, max_age_seconds=30)

        svc.cache.pop("/k")

        assert await svc.get_config("/k", use_cache=True, max_age_seconds=30) == "new"

    @pytest.mark.asyncio
    async def test_a_value_read_without_keeping_it_stays_out_of_the_cache(self) -> None:
        store = AsyncMock()
        store.get_key = AsyncMock(return_value={"tools": []})
        svc = _build_service(store)

        assert await svc.get_config("/catalog", keep_in_cache=False) == {"tools": []}
        assert "/catalog" not in svc.cache

    @pytest.mark.asyncio
    async def test_store_returns_none_falls_through_to_default(self):
        store = AsyncMock()
        store.get_key = AsyncMock(return_value=None)
        svc = _build_service(store)

        result = await svc.get_config("/unknown/key", default="fallback")

        assert result == "fallback"

    @pytest.mark.asyncio
    async def test_an_absent_key_is_remembered_until_invalidated_or_a_minute_old(self) -> None:
        """A cached read of a key no one set is not a store read every time; a write's invalidation drops it, and a
        cache that never expires (this etcd service) trusts it for a minute."""
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=[None, None, "set", "set"])
        svc = _build_service(store)
        clock = [1000.0]

        with patch("app.config.configuration_service.time.monotonic", side_effect=lambda: clock[0]):
            assert await svc.get_config("/org/settings", default={}, use_cache=True) == {}
            assert await svc.get_config("/org/settings", default={}, use_cache=True) == {}
            assert store.get_key.await_count == 1
            clock[0] += 61
            assert await svc.get_config("/org/settings", default={}, use_cache=True) == {}
            assert store.get_key.await_count == 2
            svc.cache.pop("/org/settings")  # what a write's invalidation does
            assert await svc.get_config("/org/settings", default={}, use_cache=True) == "set"
            assert await svc.get_config("/org/settings", default={}, use_cache=True) == "set"
            assert store.get_key.await_count == 3

    @pytest.mark.asyncio
    async def test_an_uncached_read_that_hid_a_failure_is_not_remembered_as_absent(self) -> None:
        # What an encrypted store does with an outage when not asked to raise: it answers None.
        store = AsyncMock()
        store.get_key = AsyncMock(return_value=None)
        svc = _build_service(store)
        assert await svc.get_config("/services/aiModels", use_cache=False) is None
        store.get_key.return_value = {"llm": []}
        assert await svc.get_config("/services/aiModels", use_cache=True, raise_on_error=True) == {"llm": []}

    @pytest.mark.asyncio
    async def test_a_failed_cached_read_is_not_remembered_as_absent(self) -> None:
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=[ConnectionError("down"), "set"])
        svc = _build_service(store)

        assert await svc.get_config("/org/settings", default={}, use_cache=True) == {}
        assert "/org/settings" not in svc.cache
        assert await svc.get_config("/org/settings", default={}, use_cache=True) == "set"
        assert store.get_key.await_count == 2

    @pytest.mark.asyncio
    async def test_store_exception_returns_default(self):
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=RuntimeError("connection lost"))
        svc = _build_service(store)

        result = await svc.get_config("/bad/key", default=42)

        assert result == 42

    @pytest.mark.asyncio
    async def test_store_exception_raises_when_asked(self):
        """For a caller that acts on absence, "could not read the store" and
        "the key is not set" must not be the same answer."""
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=RuntimeError("connection lost"))
        svc = _build_service(store)

        with pytest.raises(RuntimeError):
            await svc.get_config("/bad/key", default={}, raise_on_error=True)

    @pytest.mark.asyncio
    async def test_raise_on_error_still_answers_default_for_a_missing_key(self):
        """Only a failed read raises. A key that is simply not set is a real
        answer, and stays the default."""
        store = AsyncMock()
        store.get_key = AsyncMock(return_value=None)
        svc = _build_service(store)

        with patch.object(svc, "_get_env_fallback", return_value=None):
            result = await svc.get_config("/unset/key", default={}, raise_on_error=True)

        assert result == {}

    @pytest.mark.asyncio
    async def test_raise_on_error_does_not_substitute_an_env_fallback(self):
        """An environment fallback stands in for the stored value; answering
        with it after a failed read would still hide the failure."""
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=RuntimeError("boom"))
        svc = _build_service(store)

        with patch.object(svc, "_get_env_fallback", return_value={"env": "value"}):
            with pytest.raises(RuntimeError):
                await svc.get_config("/services/kafka", default=None, raise_on_error=True)

    @pytest.mark.asyncio
    async def test_store_exception_tries_env_fallback(self):
        """When the store raises, _get_env_fallback is tried before default."""
        store = AsyncMock()
        store.get_key = AsyncMock(side_effect=RuntimeError("boom"))
        svc = _build_service(store)

        with patch.object(
            svc, "_get_env_fallback", return_value={"env": "value"}
        ) as mock_fb:
            result = await svc.get_config("/services/kafka", default=None)

        mock_fb.assert_called_with("/services/kafka")
        assert result == {"env": "value"}

    @pytest.mark.asyncio
    async def test_store_returns_none_tries_env_fallback(self):
        store = AsyncMock()
        store.get_key = AsyncMock(return_value=None)
        svc = _build_service(store)

        with patch.object(
            svc, "_get_env_fallback", return_value={"host": "localhost"}
        ) as mock_fb:
            result = await svc.get_config("/services/redis")

        mock_fb.assert_called_with("/services/redis")
        assert result == {"host": "localhost"}
        # Also cached
        assert svc.cache["/services/redis"] == {"host": "localhost"}


# =========================================================================
# _get_env_fallback
# =========================================================================
class TestGetEnvFallback:
    """Tests for ConfigurationService._get_env_fallback."""

    def test_kafka_fallback_basic(self):
        svc = _build_service()

        env = {
            "KAFKA_BROKERS": "broker1:9092,broker2:9093",
            "KAFKA_SSL": "true",
        }
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/kafka")

        assert result is not None
        assert result["host"] == "broker1"
        assert result["port"] == 9092
        assert result["bootstrap_servers"] == ["broker1:9092", "broker2:9093"]
        assert result["ssl"] is True
        assert "sasl" not in result

    def test_kafka_fallback_with_sasl(self):
        svc = _build_service()

        env = {
            "KAFKA_BROKERS": "broker:9092",
            "KAFKA_SSL": "false",
            "KAFKA_USERNAME": "admin",
            "KAFKA_PASSWORD": "secret",
            "KAFKA_SASL_MECHANISM": "plain",
        }
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/kafka")

        assert result["sasl"]["mechanism"] == "plain"
        assert result["sasl"]["username"] == "admin"
        assert result["sasl"]["password"] == "secret"

    def test_kafka_fallback_no_brokers_returns_none(self):
        svc = _build_service()

        with patch("app.config.configuration_service.os.getenv", return_value=None):
            result = svc._get_env_fallback("/services/kafka")

        assert result is None

    def test_kafka_broker_without_port(self):
        svc = _build_service()

        env = {"KAFKA_BROKERS": "broker-no-port", "KAFKA_SSL": ""}
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/kafka")

        assert result["host"] == "broker-no-port"
        assert result["port"] == 9092
        assert result["ssl"] is False

    def test_arangodb_fallback(self):
        svc = _build_service()

        env = {
            "ARANGO_URL": "http://localhost:8529",
            "ARANGO_USERNAME": "admin",
            "ARANGO_PASSWORD": "pass",
            "ARANGO_DB_NAME": "mydb",
        }
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/arangodb")

        assert result == {
            "url": "http://localhost:8529",
            "username": "admin",
            "password": "pass",
            "db": "mydb",
        }

    def test_arangodb_fallback_defaults(self):
        svc = _build_service()

        env = {"ARANGO_URL": "http://arango:8529"}
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/arangodb")

        assert result["username"] == "root"
        assert result["db"] == "es"

    def test_arangodb_fallback_no_url_returns_none(self):
        svc = _build_service()

        with patch("app.config.configuration_service.os.getenv", return_value=None):
            result = svc._get_env_fallback("/services/arangodb")

        assert result is None

    def test_redis_fallback(self):
        svc = _build_service()

        env = {
            "REDIS_HOST": "redis.local",
            "REDIS_PORT": "6380",
            "REDIS_PASSWORD": "s3cret",
        }
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/redis")

        assert result == {"host": "redis.local", "port": 6380, "password": "s3cret"}

    def test_redis_fallback_empty_password_becomes_none(self):
        svc = _build_service()

        env = {
            "REDIS_HOST": "localhost",
            "REDIS_PORT": "6379",
            "REDIS_PASSWORD": "   ",
        }
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/redis")

        assert result["password"] is None

    def test_redis_fallback_no_host_returns_none(self):
        svc = _build_service()

        with patch("app.config.configuration_service.os.getenv", return_value=None):
            result = svc._get_env_fallback("/services/redis")

        assert result is None

    def test_qdrant_fallback(self):
        svc = _build_service()

        env = {
            "QDRANT_HOST": "qdrant.local",
            "QDRANT_GRPC_PORT": "6334",
            "QDRANT_API_KEY": "my-key",
        }
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/qdrant")

        assert result == {"host": "qdrant.local", "port": 6333, "grpcPort": 6334, "apiKey": "my-key"}

    def test_qdrant_fallback_defaults(self):
        svc = _build_service()

        env = {"QDRANT_HOST": "q"}
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/qdrant")

        assert result["grpcPort"] == 6334
        assert result["apiKey"] == "qdrant"

    def test_qdrant_fallback_blank_grpc_port_is_unset(self) -> None:
        svc = _build_service()

        env = {"QDRANT_HOST": "q", "QDRANT_GRPC_PORT": ""}
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            result = svc._get_env_fallback("/services/qdrant")

        assert result["grpcPort"] == 6334

    def test_qdrant_fallback_no_host_returns_none(self):
        svc = _build_service()

        with patch("app.config.configuration_service.os.getenv", return_value=None):
            result = svc._get_env_fallback("/services/qdrant")

        assert result is None

    def test_unknown_key_returns_none(self):
        svc = _build_service()

        result = svc._get_env_fallback("/some/random/key")

        assert result is None


# =========================================================================
# set_config
# =========================================================================
class TestSetConfig:
    """Tests for ConfigurationService.set_config."""

    @pytest.mark.asyncio
    async def test_set_stores_and_caches(self):
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=True)
        svc = _build_service(store)

        result = await svc.set_config("/my/key", "value1")

        assert result is True
        # A key the store encrypts can be created here, never replaced (see TestPlainWritesAreRefused).
        store.create_key.assert_awaited_once_with("/my/key", "value1", overwrite=False)
        assert svc.cache["/my/key"] == "value1"

    @pytest.mark.asyncio
    async def test_a_ttl_reaches_the_store(self) -> None:
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=True)
        svc = _build_service(store)

        assert await svc.set_config("/my/key", {"v": 1}, ttl_seconds=86400) is True

        store.create_key.assert_awaited_once_with("/my/key", {"v": 1}, overwrite=True, ttl=86400)

    @pytest.mark.asyncio
    async def test_a_value_written_without_keeping_it_leaves_no_stale_copy(self) -> None:
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=True)
        svc = _build_service(store)
        svc.cache["/catalog"] = "older"

        assert await svc.set_config("/catalog", {"tools": []}, keep_in_cache=False) is True
        assert "/catalog" not in svc.cache

    @pytest.mark.asyncio
    async def test_set_publishes_invalidation_for_redis(self):
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=True)
        svc = _build_service(store, kv_store_type="redis")

        await svc.set_config("/my/key", "val")

        store.publish_change.assert_awaited_once_with("/my/key")

    @pytest.mark.asyncio
    async def test_set_publishes_invalidation_for_etcd_too(self):
        """R15: publish_change is called unconditionally; etcd's own store
        implementation is the one that no-ops, not ConfigurationService."""
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=True)
        svc = _build_service(store, kv_store_type="etcd")

        await svc.set_config("/k", "v")

        store.publish_change.assert_awaited_once_with("/k")

    @pytest.mark.asyncio
    async def test_set_store_failure_returns_false(self):
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=False)
        svc = _build_service(store)

        result = await svc.set_config("/k", "v")

        assert result is False
        assert "/k" not in svc.cache

    @pytest.mark.asyncio
    async def test_set_store_exception_returns_false(self):
        store = AsyncMock()
        store.create_key = AsyncMock(side_effect=RuntimeError("disk full"))
        svc = _build_service(store)

        result = await svc.set_config("/k", "v")

        assert result is False

    @pytest.mark.asyncio
    async def test_without_asking_a_store_failure_is_false_and_logged_once(self, caplog) -> None:
        store = AsyncMock()
        store.create_key = AsyncMock(side_effect=ConnectionError("kv down"))
        svc = _build_service(store)

        with caplog.at_level(logging.DEBUG, logger="test-config"):
            assert await svc.set_config("/k", "v") is False

        assert [r.levelno for r in caplog.records if getattr(r, "event_name", None) == "config.set.failed"] == [logging.ERROR]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [ConnectionError("kv down"), TimeoutError()], ids=["connection", "timeout"])
    async def test_a_caller_that_asks_gets_the_store_failure_unlogged(self, caplog, failure) -> None:
        store = AsyncMock()
        store.create_key = AsyncMock(side_effect=failure)
        svc = _build_service(store)

        with caplog.at_level(logging.DEBUG, logger="test-config"), pytest.raises(type(failure)) as raised:
            await svc.set_config("/k", "v", raise_on_error=True)

        assert raised.value is failure
        assert "/k" not in svc.cache
        assert not [r for r in caplog.records if r.getMessage() == "config.set.failed" or r.levelno >= logging.WARNING]
        assert_text_free(caplog.records, "kv down")

    @pytest.mark.asyncio
    async def test_a_store_that_answers_false_is_false_even_when_asked(self) -> None:
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=False)
        svc = _build_service(store)

        assert await svc.set_config("/k", "v", raise_on_error=True) is False
        assert "/k" not in svc.cache


# =========================================================================
# update_config
# =========================================================================
class TestCreateConfigIfAbsentTtl:
    @pytest.mark.asyncio
    async def test_ttl_is_passed_to_the_store(self) -> None:
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=True)
        svc = _build_service(store)

        assert await svc.create_config_if_absent("/lock", {"owner": "a"}, ttl_seconds=60) is True

        store.create_key.assert_awaited_once_with("/lock", {"owner": "a"}, overwrite=False, ttl=60)

    @pytest.mark.asyncio
    async def test_no_ttl_by_default(self) -> None:
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=False)
        svc = _build_service(store)

        assert await svc.create_config_if_absent("/k", "v") is False

        store.create_key.assert_awaited_once_with("/k", "v", overwrite=False, ttl=None)


class TestCompareAndSetConfig:
    @pytest.mark.asyncio
    async def test_a_win_evicts_the_cached_value_and_publishes(self) -> None:
        """Not cached: a later writer's invalidation can land while this call waits for the store, and caching
        ``new`` after it would serve the older value until the next change."""
        store = AsyncMock()
        store.get_for_update = AsyncMock(return_value=({"n": 1}, b"raw"))
        store.compare_and_set = AsyncMock(return_value=True)
        svc = _build_service(store)
        svc.cache["/k"] = {"n": 1}

        assert await svc.compare_and_set_config("/k", {"n": 1}, {"n": 2}) is True

        store.compare_and_set.assert_awaited_once_with("/k", b"raw", {"n": 2})  # swaps the exact bytes it read
        store.publish_change.assert_awaited_once_with("/k")
        assert "/k" not in svc.cache

    @pytest.mark.asyncio
    async def test_a_loss_drops_the_cached_value_and_publishes_nothing(self) -> None:
        store = AsyncMock()
        store.get_for_update = AsyncMock(return_value=({"n": 1}, b"raw"))
        store.compare_and_set = AsyncMock(return_value=False)
        svc = _build_service(store)
        svc.cache["/k"] = {"n": 1}

        assert await svc.compare_and_set_config("/k", {"n": 1}, {"n": 2}) is False

        assert "/k" not in svc.cache
        store.publish_change.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_store_failure_raises_instead_of_reading_as_a_lost_race(self) -> None:
        store = AsyncMock()
        store.get_for_update = AsyncMock(return_value=({"n": 1}, b"raw"))
        store.compare_and_set = AsyncMock(side_effect=ConnectionError("down"))
        svc = _build_service(store)
        svc.cache["/k"] = {"n": 1}

        with pytest.raises(ConnectionError):
            await svc.compare_and_set_config("/k", {"n": 1}, {"n": 2})
        assert svc.cache["/k"] == {"n": 1}

    @pytest.mark.asyncio
    async def test_a_read_modify_write_loop_keeps_both_writers_updates(self) -> None:
        """What the primitive is for: two writers append to one list, and neither entry is lost."""
        from app.config.providers.in_memory_store import InMemoryKeyValueStore

        svc = _build_service(InMemoryKeyValueStore(MagicMock()))
        await svc.set_config("/list", [])

        async def append(item: str) -> None:
            while True:
                current = await svc.get_config("/list", use_cache=False, raise_on_error=True)
                await asyncio.sleep(0)  # let the other writer read the same value
                if await svc.compare_and_set_config("/list", current, [*current, item]):
                    return

        await asyncio.gather(append("a"), append("b"))

        assert sorted(await svc.get_config("/list", use_cache=False)) == ["a", "b"]


class TestUpdateConfig:
    """Tests for ConfigurationService.update_config: read the stored bytes, mutate, write only if unchanged."""

    @staticmethod
    def _store(value="old", raw=b"raw", swapped=True) -> AsyncMock:
        store = AsyncMock()
        store.get_for_update = AsyncMock(return_value=(value, raw))
        store.get_raw = AsyncMock(return_value=raw)
        store.decode_raw = MagicMock(return_value=value)
        store.compare_and_set = AsyncMock(return_value=swapped)
        return store

    @pytest.mark.asyncio
    async def test_update_writes_the_mutation_against_the_bytes_it_read(self):
        store = self._store()
        svc = _build_service(store)

        assert await svc.update_config("/k", lambda current: f"{current}+new") is True

        store.compare_and_set.assert_awaited_once_with("/k", b"raw", "old+new")
        assert svc.cache["/k"] == "old+new"

    @pytest.mark.asyncio
    async def test_update_of_an_absent_key_creates_it_from_the_default(self):
        store = self._store(value=None, raw=None)
        svc = _build_service(store)

        await svc.update_config("/new/key", lambda current: [*current, 1], default=[])

        store.compare_and_set.assert_awaited_once_with("/new/key", None, [1])

    @pytest.mark.asyncio
    async def test_a_lost_race_is_retried_and_then_a_conflict(self):
        store = self._store(swapped=False)
        svc = _build_service(store)

        with pytest.raises(ConfigConflict):
            await svc.update_config("/k", lambda current: "x", max_attempts=3)

        assert store.compare_and_set.await_count == 3
        assert "/k" not in svc.cache

    @pytest.mark.asyncio
    async def test_a_store_failure_raises_and_is_not_a_conflict(self):
        store = self._store()
        store.compare_and_set = AsyncMock(side_effect=ConnectionError("down"))
        svc = _build_service(store)

        with pytest.raises(ConnectionError):
            await svc.update_config("/k", lambda current: "x")

    @pytest.mark.asyncio
    async def test_no_change_writes_nothing(self):
        store = self._store()
        svc = _build_service(store)

        assert await svc.update_config("/k", lambda current: NO_CHANGE) is True

        store.compare_and_set.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_store_failure_raises_once_and_logs_nothing_itself(self, caplog) -> None:
        """A store failure in the compare-and-set is raised as itself, never answered False or as a conflict: the caller
        logs it once, with its own classification."""
        store = self._store()
        store.compare_and_set = AsyncMock(side_effect=ConnectionError("Failed to compare-and-set key: etcd down"))
        svc = _build_service(store)
        caplog.set_level(logging.DEBUG, logger="test-config")

        with pytest.raises(ConnectionError):
            await svc.update_config("/k", lambda _current: "new")

        assert store.compare_and_set.await_count == 1
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.asyncio
    async def test_update_publishes_invalidation_for_redis(self):
        store = self._store()
        svc = _build_service(store, kv_store_type="redis")

        await svc.update_config("/k", lambda current: "new")

        store.publish_change.assert_awaited_once_with("/k")


# =========================================================================
# delete_config
# =========================================================================
class TestDeleteConfig:
    """Tests for ConfigurationService.delete_config."""

    @pytest.mark.asyncio
    async def test_delete_removes_from_store_and_cache(self):
        store = AsyncMock()
        store.delete_key = AsyncMock(return_value=True)
        svc = _build_service(store)
        svc.cache["/k"] = "val"

        result = await svc.delete_config("/k")

        assert result is True
        store.delete_key.assert_awaited_once_with("/k")
        assert "/k" not in svc.cache

    @pytest.mark.asyncio
    async def test_delete_nonexistent_returns_false(self):
        store = AsyncMock()
        store.delete_key = AsyncMock(return_value=False)
        svc = _build_service(store)

        result = await svc.delete_config("/missing")

        assert result is False

    @pytest.mark.asyncio
    async def test_delete_store_exception_returns_false(self):
        store = AsyncMock()
        store.delete_key = AsyncMock(side_effect=RuntimeError("boom"))
        svc = _build_service(store)

        result = await svc.delete_config("/k")

        assert result is False

    @pytest.mark.asyncio
    async def test_delete_absent_key_logs_debug_not_error(self, caplog) -> None:
        store = AsyncMock()
        store.delete_key = AsyncMock(return_value=False)
        svc = _build_service(store)
        caplog.set_level(logging.DEBUG, logger="test-config")

        assert await svc.delete_config("/missing") is False

        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert any(r.levelno == logging.DEBUG and "/missing" in r.getMessage() for r in caplog.records)
        store.publish_change.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_store_failure_logs_one_classified_error(self, caplog) -> None:
        store = AsyncMock()
        store.delete_key = AsyncMock(side_effect=ConnectionError("Failed to delete key: Error 111 connecting"))
        svc = _build_service(store)
        svc.cache["/k"] = "val"
        caplog.set_level(logging.DEBUG, logger="test-config")

        assert await svc.delete_config("/k") is False

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert errors[0].getMessage() == "config.delete.failed"
        assert errors[0].error_class == "unavailable"
        assert errors[0].config_path == "/k"
        assert errors[0].exc_text
        # The store may have deleted it before the reply was lost: the copy cached here is dropped.
        assert "/k" not in svc.cache

    @pytest.mark.asyncio
    async def test_delete_absent_key_drops_a_stale_cached_copy(self) -> None:
        from app.config.providers.in_memory_store import InMemoryKeyValueStore

        svc = _build_service(InMemoryKeyValueStore(logging.getLogger("test-config-store")))
        svc.cache["/k"] = "stale"

        assert await svc.delete_config("/k") is False

        assert "/k" not in svc.cache
        assert await svc.get_config("/k", use_cache=True) is None

    @pytest.mark.asyncio
    async def test_delete_twice_on_real_store_errors_never(self, caplog) -> None:
        from app.config.providers.in_memory_store import InMemoryKeyValueStore

        store = InMemoryKeyValueStore(logging.getLogger("test-config-store"))
        await store.create_key("/k", {"a": 1})
        svc = _build_service(store)
        caplog.set_level(logging.DEBUG, logger="test-config")

        assert await svc.delete_config("/k") is True
        assert await svc.delete_config("/k") is False

        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.asyncio
    async def test_delete_publishes_invalidation_for_redis(self):
        store = AsyncMock()
        store.delete_key = AsyncMock(return_value=True)
        svc = _build_service(store, kv_store_type="redis")

        await svc.delete_config("/k")

        store.publish_change.assert_awaited_once_with("/k")

    @pytest.mark.asyncio
    async def test_the_cached_copy_is_gone_before_the_invalidation_is_published(self) -> None:
        store = AsyncMock()
        store.delete_key = AsyncMock(return_value=True)
        svc = _build_service(store, kv_store_type="redis")
        svc.cache["/k"] = {"a": 1}
        seen: list[object] = []

        async def publish(key: str) -> None:
            seen.append(svc.cache.get(key))  # what a cached read would get while the publish is awaited

        store.publish_change = AsyncMock(side_effect=publish)

        await svc.delete_config("/k")

        assert seen == [None]


class TestDeleteConfigConfirmed:
    """delete_config_confirmed: True when the key is gone after the call, whatever delete_config answered."""

    @pytest.mark.asyncio
    async def test_a_delete_the_store_confirms_is_not_read_back(self) -> None:
        from app.config.configuration_service import delete_config_confirmed

        store = AsyncMock()
        store.delete_key = AsyncMock(return_value=True)

        assert await delete_config_confirmed(_build_service(store), "/k") is True
        store.get_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_false_answer_for_a_key_that_is_gone_is_done(self) -> None:
        """etcd: a delete retried after its answer was lost finds nothing and answers False."""
        from app.config.configuration_service import delete_config_confirmed
        from app.config.providers.in_memory_store import InMemoryKeyValueStore

        svc = _build_service(InMemoryKeyValueStore(logging.getLogger("test-config-store")))

        assert await delete_config_confirmed(svc, "/k") is True

    @pytest.mark.asyncio
    async def test_a_delete_whose_reply_was_lost_leaves_no_cached_copy(self) -> None:
        """The store deleted the key but the call raised: the read-back finds it gone, and the copy
        cached before the delete must not be served afterwards."""
        from app.config.configuration_service import delete_config_confirmed

        store = AsyncMock()
        store.delete_key = AsyncMock(side_effect=ConnectionError("reply lost"))
        store.get_key = AsyncMock(return_value=None)
        svc = _build_service(store)
        svc.cache["/k"] = "stale"

        assert await delete_config_confirmed(svc, "/k") is True
        assert await svc.get_config("/k", use_cache=True) is None

    @pytest.mark.asyncio
    async def test_a_key_still_there_is_not_done(self) -> None:
        from app.config.configuration_service import delete_config_confirmed

        store = AsyncMock()
        store.delete_key = AsyncMock(return_value=False)
        store.get_key = AsyncMock(return_value={"a": 1})

        assert await delete_config_confirmed(_build_service(store), "/k") is False
        store.get_key.assert_awaited_once_with("/k", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_a_read_back_the_store_cannot_answer_raises(self) -> None:
        from app.config.configuration_service import delete_config_confirmed

        store = AsyncMock()
        store.delete_key = AsyncMock(return_value=False)
        store.get_key = AsyncMock(side_effect=ConnectionError("store down"))

        with pytest.raises(ConnectionError):
            await delete_config_confirmed(_build_service(store), "/k")


# =========================================================================
# clear_cache
# =========================================================================
class TestClearCache:
    """Tests for ConfigurationService.clear_cache."""

    def test_clear_cache_empties_lru(self):
        svc = _build_service()
        svc.cache["/a"] = 1
        svc.cache["/b"] = 2

        svc.clear_cache()

        assert len(svc.cache) == 0

    def test_clear_cache_is_idempotent(self):
        svc = _build_service()
        svc.clear_cache()
        svc.clear_cache()
        assert len(svc.cache) == 0


# =========================================================================
# _invalidation_callback (R15: single backend-agnostic callback; etcd's own
# prefix-watch adapter and Redis's Pub/Sub subscriber both decode down to a
# plain key string before calling this, so there is nothing per-backend left
# to test here.)
# =========================================================================
class TestInvalidationCallback:
    """Tests for ConfigurationService._invalidation_callback."""

    def test_clear_all_clears_entire_cache(self):
        svc = _build_service()
        svc.cache["/a"] = 1
        svc.cache["/b"] = 2

        svc._invalidation_callback("__CLEAR_ALL__")

        assert len(svc.cache) == 0

    def test_specific_key_removes_only_that_key(self):
        svc = _build_service()
        svc.cache["/a"] = 1
        svc.cache["/b"] = 2

        svc._invalidation_callback("/a")

        assert "/a" not in svc.cache
        assert svc.cache["/b"] == 2

    def test_missing_key_does_not_raise(self):
        svc = _build_service()

        # Should not raise even if key is absent
        svc._invalidation_callback("/nonexistent")

    def test_exception_does_not_raise(self):
        svc = _build_service()
        svc.cache = MagicMock()
        svc.cache.pop.side_effect = Exception("boom")

        # Should not raise
        svc._invalidation_callback("/a")


class TestCacheLock:
    """The LRU cache is shared by every event loop's thread and the watch thread, and even
    a read reorders it, so every access must hold ``_cache_lock``."""

    @staticmethod
    def _spy_cache(svc, items) -> tuple[list[str], list[str]]:
        from cachetools import LRUCache

        lock = svc._cache_lock
        seen: list[str] = []
        unguarded: list[str] = []

        class _Spy(LRUCache):
            armed = False

            def _check(self, op) -> None:
                if self.armed:
                    seen.append(op)
                    if not lock.locked():
                        unguarded.append(op)

            def __contains__(self, key) -> bool:
                self._check("contains")
                return super().__contains__(key)

            def __getitem__(self, key) -> object:
                self._check("get")
                return super().__getitem__(key)

            def __setitem__(self, key, value) -> None:
                self._check("set")
                super().__setitem__(key, value)

            def __delitem__(self, key) -> None:
                self._check("del")
                super().__delitem__(key)

        spy = _Spy(maxsize=10)
        for key, value in items.items():
            spy[key] = value
        spy.armed = True
        svc.cache = spy
        return seen, unguarded

    @pytest.mark.asyncio
    async def test_every_cache_access_holds_the_lock(self) -> None:
        store = AsyncMock()
        store.get_key = AsyncMock(return_value="stored")
        store.create_key = AsyncMock(return_value=True)
        store.delete_key = AsyncMock(return_value=True)
        svc = _build_service(store)
        seen, unguarded = self._spy_cache(svc, {"/hit": "cached"})

        assert await svc.get_config("/hit", use_cache=True) == "cached"
        assert await svc.get_config("/miss", use_cache=True) == "stored"
        store.get_key.return_value = None
        with patch.object(svc, "_get_env_fallback", return_value={"from": "env"}):
            assert await svc.get_config("/env") == {"from": "env"}
        store.get_key.return_value = "old"
        store.get_for_update = AsyncMock(return_value=("old", b"raw"))
        store.get_raw = AsyncMock(return_value=b"raw")
        store.decode_raw = MagicMock(return_value="old")
        store.compare_and_set = AsyncMock(return_value=True)
        assert await svc.set_config("/a", 1)
        assert await svc.update_config("/a", lambda _current: 2)
        assert await svc.delete_config("/a")
        assert await svc.create_config_if_absent("/b", 1)
        store.create_key.return_value = False
        assert not await svc.create_config_if_absent("/b", 1)
        store.get_for_update = AsyncMock(return_value=(None, None))
        store.compare_and_set = AsyncMock(return_value=True)
        assert await svc.compare_and_set_config("/c", None, 1)
        store.compare_and_set.return_value = False
        assert not await svc.compare_and_set_config("/c", None, 2)
        svc._invalidation_callback("/hit")
        svc._invalidation_callback("__CLEAR_ALL__")
        svc.clear_cache()

        assert {"contains", "get", "set", "del"} <= set(seen)
        assert unguarded == []


# =========================================================================
# close
# =========================================================================
class TestClose:
    """Tests for ConfigurationService.close."""

    @pytest.mark.asyncio
    async def test_close_calls_store_close(self):
        store = AsyncMock()
        svc = _build_service(store)

        await svc.close()

        store.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_close_when_store_is_none(self):
        svc = _build_service()
        svc.store = None

        # Should not raise
        await svc.close()

    @pytest.mark.asyncio
    async def test_close_when_store_raises(self):
        store = AsyncMock()
        store.close.side_effect = RuntimeError("close error")
        svc = _build_service(store)

        # Should not raise
        await svc.close()

    @pytest.mark.asyncio
    async def test_close_cancels_already_established_task_subscription(self):
        """Once the watch thread has registered an asyncio.Task subscription
        handle, close() must cancel it via call_soon_threadsafe under the
        pubsub-state lock (regression for the lock-based rewrite guarding the
        shutdown race in test_close_during_watch_setup_prevents_late_subscribe)."""
        store = AsyncMock()
        svc = _build_service(store, kv_store_type="redis")

        async def _never_completes() -> None:
            await asyncio.sleep(3600)

        fake_task = asyncio.ensure_future(_never_completes())
        fake_loop = MagicMock()
        svc._change_subscription = fake_task
        svc._pubsub_loop = fake_loop

        await svc.close()

        fake_loop.call_soon_threadsafe.assert_called_once_with(fake_task.cancel)

        fake_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await fake_task

    @pytest.mark.asyncio
    async def test_close_cancels_non_task_subscription_via_store(self):
        """A non-Task handle (e.g. etcd's watch id) is cancelled through
        store.unsubscribe_changes() rather than the event loop."""
        store = AsyncMock()
        svc = _build_service(store, kv_store_type="etcd")
        svc._change_subscription = "etcd-watch-id-42"

        await svc.close()

        store.unsubscribe_changes.assert_awaited_once_with("etcd-watch-id-42")

    @pytest.mark.asyncio
    async def test_close_during_watch_setup_prevents_late_subscribe(self):
        """Regression: if close() runs while the watch thread is still
        inside watch setup (e.g. the migration-flag check) — before
        _change_subscription has been assigned — the watch thread must
        observe _stopping once it reaches the subscribe step and bail out,
        rather than subscribing on a store that close() is about to (or
        already did) close."""
        paused = threading.Event()
        resume = threading.Event()

        async def slow_get(key):
            paused.set()
            resume.wait(timeout=5.0)
            return None

        underlying_store = MagicMock()
        underlying_store.get_key = slow_get

        store = MagicMock()
        store.store = underlying_store
        store.subscribe_changes = AsyncMock()
        store.close = AsyncMock()

        svc = _build_service(store, kv_store_type="redis")
        svc._start_watch()

        assert paused.wait(timeout=2.0), "watch thread never reached the migration check"

        with patch.object(threading.Thread, "join"):
            await svc.close()

        resume.set()
        svc.watch_thread.join(timeout=2.0)

        store.subscribe_changes.assert_not_called()


# =========================================================================
# _publish_cache_invalidation
# =========================================================================
class TestPublishCacheInvalidation:
    """Tests for ConfigurationService._publish_cache_invalidation."""

    @pytest.mark.asyncio
    async def test_publish_called_for_etcd_too(self):
        """R15: no branching on KV store type -- etcd's own store
        implementation is the no-op, not ConfigurationService."""
        store = AsyncMock()
        svc = _build_service(store, kv_store_type="etcd")

        await svc._publish_cache_invalidation("/key")

        store.publish_change.assert_awaited_once_with("/key")

    @pytest.mark.asyncio
    async def test_publish_called_for_redis(self):
        store = AsyncMock()
        svc = _build_service(store, kv_store_type="redis")

        await svc._publish_cache_invalidation("/key")

        store.publish_change.assert_awaited_once_with("/key")

    @pytest.mark.asyncio
    async def test_publish_warns_when_store_lacks_method(self):
        store = AsyncMock(spec=[])
        svc = _build_service(store, kv_store_type="redis")

        # Should not raise, just warn
        await svc._publish_cache_invalidation("/key")

    @pytest.mark.asyncio
    async def test_publish_exception_does_not_raise(self):
        store = AsyncMock()
        store.publish_change = AsyncMock(side_effect=RuntimeError("pub fail"))
        svc = _build_service(store, kv_store_type="redis")

        # Should not raise
        await svc._publish_cache_invalidation("/key")


# =========================================================================
# list_keys_in_directory
# =========================================================================
class TestListKeysInDirectory:
    """Tests for ConfigurationService.list_keys_in_directory."""

    @pytest.mark.asyncio
    async def test_delegates_to_store(self):
        store = AsyncMock()
        store.list_keys_in_directory = AsyncMock(return_value=["/dir/key1", "/dir/key2"])
        svc = _build_service(store)

        result = await svc.list_keys_in_directory("/dir")

        assert result == ["/dir/key1", "/dir/key2"]
        store.list_keys_in_directory.assert_awaited_once_with("/dir")


# =========================================================================
# update_config - additional edge cases
# =========================================================================
# =========================================================================
# set_config - additional edge cases
# =========================================================================
class TestSetConfigEdgeCases:
    """Additional edge cases for ConfigurationService.set_config."""

    @pytest.mark.asyncio
    async def test_set_store_create_key_raises_returns_false(self):
        store = AsyncMock()
        store.create_key = AsyncMock(side_effect=RuntimeError("disk full"))
        svc = _build_service(store)

        result = await svc.set_config("/k", "v")

        assert result is False

    @pytest.mark.asyncio
    async def test_set_config_complex_value(self):
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=True)
        svc = _build_service(store)

        value = {"nested": {"key": [1, 2, 3]}}
        result = await svc.set_config("/complex", value)

        assert result is True
        assert svc.cache["/complex"] == value

# =============================================================================


# =============================================================================
# set_config: additional store-error/exception paths
# =============================================================================
class TestSetConfigPaths:
    """Test set_config success, failure, and exception paths."""

    @pytest.mark.asyncio
    async def test_set_config_store_error_returns_false(self):
        svc = _build_service()
        svc.store.create_key = AsyncMock(side_effect=RuntimeError("store exploded"))

        result = await svc.set_config("/test/key", "value")
        assert result is False

    @pytest.mark.asyncio
    async def test_set_config_store_returns_false(self):
        svc = _build_service()
        svc.store.create_key = AsyncMock(return_value=False)

        result = await svc.set_config("/test/key", "value")
        assert result is False

    @pytest.mark.asyncio
    async def test_set_config_success_publishes_invalidation(self):
        svc = _build_service()
        svc.store.create_key = AsyncMock(return_value=True)
        svc._publish_cache_invalidation = AsyncMock()

        result = await svc.set_config("/test/key", "test_value")
        assert result is True
        svc._publish_cache_invalidation.assert_awaited_once_with("/test/key")
        assert svc.cache["/test/key"] == "test_value"

    @pytest.mark.asyncio
    async def test_set_config_outer_exception_returns_false(self):
        svc = _build_service()
        svc.store.create_key = AsyncMock(return_value=True)
        svc._publish_cache_invalidation = AsyncMock(side_effect=RuntimeError("pubsub down"))

        result = await svc.set_config("/test/key", "value")
        assert result is False


# =============================================================================
# __init__ edge cases
# =============================================================================
class TestConfigServiceInit:
    """Tests for ConfigurationService.__init__."""

    def test_missing_secret_key_raises(self):
        with (
            patch("app.config.configuration_service.os.getenv", return_value=None),
            patch("app.config.configuration_service.EncryptionService.get_instance"),
        ):
            from app.config.configuration_service import ConfigurationService

            with pytest.raises(ValueError, match="SECRET_KEY"):
                ConfigurationService(
                    logger=logging.getLogger("test"),
                    key_value_store=AsyncMock(),
                )


# =============================================================================
# _start_watch (R15: single backend-agnostic watch thread; every backend's
# KeyValueStore.subscribe_changes() is awaited the same way, so there is no
# per-backend dispatch left to test.)
# =============================================================================
class TestStartWatch:
    """Tests for ConfigurationService._start_watch."""

    def _run_watch_sync(self, svc, timeout: float = 10.0) -> None:
        svc._start_watch()
        svc.watch_thread.join(timeout=timeout)

    def test_subscribes_and_clears_cache(self):
        """The watch thread registers the subscription and clears the cache
        once it is active, regardless of backend."""
        store = AsyncMock()
        store.store = None  # no nested Redis client -> migration check skipped
        store.subscribe_changes = AsyncMock(return_value="handle-1")
        svc = _build_service(store, kv_store_type="etcd")
        svc.clear_cache = MagicMock()

        self._run_watch_sync(svc)

        store.subscribe_changes.assert_awaited_once_with(svc._invalidation_callback)
        assert svc._change_subscription == "handle-1"
        svc.clear_cache.assert_called_once()

    def test_migration_flag_true_clears_cache_before_subscribe(self):
        """When the etcd->Redis migration flag is set, the cache is cleared
        an extra time before the subscription is even registered."""
        underlying_store = MagicMock()
        underlying_store.get_key = AsyncMock(return_value=True)

        store = AsyncMock()
        store.store = underlying_store
        store.subscribe_changes = AsyncMock(return_value="handle-1")
        svc = _build_service(store, kv_store_type="redis")
        svc.clear_cache = MagicMock()

        self._run_watch_sync(svc)

        assert svc.clear_cache.call_count >= 2

    def test_migration_flag_false_clears_cache_once(self):
        underlying_store = MagicMock()
        underlying_store.get_key = AsyncMock(return_value=False)

        store = AsyncMock()
        store.store = underlying_store
        store.subscribe_changes = AsyncMock(return_value="handle-1")
        svc = _build_service(store, kv_store_type="redis")
        svc.clear_cache = MagicMock()

        self._run_watch_sync(svc)

        assert svc.clear_cache.call_count == 1

    def test_migration_check_exception_does_not_block_subscribe(self):
        underlying_store = MagicMock()
        underlying_store.get_key = AsyncMock(side_effect=RuntimeError("redis down"))

        store = AsyncMock()
        store.store = underlying_store
        store.subscribe_changes = AsyncMock(return_value="handle-1")
        svc = _build_service(store, kv_store_type="redis")

        self._run_watch_sync(svc)

        store.subscribe_changes.assert_awaited_once()

    def test_cancelled_error_during_subscribe_is_handled(self):
        store = AsyncMock()
        store.store = None
        store.subscribe_changes = AsyncMock(side_effect=asyncio.CancelledError())
        svc = _build_service(store, kv_store_type="etcd")

        # Should not raise, and the thread should exit cleanly.
        self._run_watch_sync(svc)
        assert svc.watch_thread.is_alive() is False

    def test_general_exception_during_subscribe_is_logged_not_raised(self):
        store = AsyncMock()
        store.store = None
        store.subscribe_changes = AsyncMock(side_effect=RuntimeError("boom"))
        svc = _build_service(store, kv_store_type="etcd")

        # Should not raise, and the thread should exit cleanly.
        self._run_watch_sync(svc)
        assert svc.watch_thread.is_alive() is False


class TestCloseSubscriptionHandles:
    """Coverage for the shutdown paths the R15 rewrite reshaped.

    `close()` used to know, statically, that Redis gave it an asyncio.Task
    and etcd gave it a watch id. Now it gets one opaque handle from
    `store.subscribe_changes()` and has to dispatch on its type, so both
    arms — and the lock-timeout arm above them — need pinning.
    """

    @pytest.mark.asyncio
    async def test_a_non_task_handle_is_cancelled_through_the_store(self):
        """etcd's watch id is an int, not a Task: it must go back to the
        store's own `unsubscribe_changes`, not to `loop.call_soon_threadsafe`."""
        store = AsyncMock()
        svc = _build_service(store, kv_store_type="etcd")
        svc._change_subscription = 4242
        svc._pubsub_loop = MagicMock()

        await svc.close()

        store.unsubscribe_changes.assert_awaited_once_with(4242)
        svc._pubsub_loop.call_soon_threadsafe.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failing_unsubscribe_does_not_abort_shutdown(self):
        store = AsyncMock()
        store.unsubscribe_changes.side_effect = RuntimeError("etcd gone")
        svc = _build_service(store, kv_store_type="etcd")
        svc._change_subscription = 4242

        await svc.close()

        # The store is still closed even though cancelling the watch failed.
        store.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_handle_is_cleared_so_a_second_close_is_a_no_op(self):
        store = AsyncMock()
        svc = _build_service(store, kv_store_type="etcd")
        svc._change_subscription = 7

        await svc.close()
        await svc.close()

        assert svc._change_subscription is None
        store.unsubscribe_changes.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_close_proceeds_when_the_state_lock_is_held(self, caplog):
        """A watch thread wedged inside `subscribe_changes` holds the lock
        forever; shutdown must time out and continue rather than hang."""
        store = AsyncMock()
        svc = _build_service(store, kv_store_type="redis")
        svc._pubsub_state_lock.acquire()
        try:
            with (
                caplog.at_level(logging.WARNING),
                patch(
                    "app.config.configuration_service._PUBSUB_LOCK_TIMEOUT_SECONDS",
                    0.05,
                ),
            ):
                await svc.close()
            assert "Timed out waiting for the change-subscription state lock" in caplog.text
        finally:
            svc._pubsub_state_lock.release()

        store.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_dead_pubsub_loop_does_not_break_shutdown(self):
        """`call_soon_threadsafe` raises RuntimeError once the watch thread's
        loop has closed; that must not stop the store from being closed."""
        store = AsyncMock()
        svc = _build_service(store, kv_store_type="redis")

        async def _never_completes() -> None:
            await asyncio.sleep(3600)

        task = asyncio.ensure_future(_never_completes())
        loop = MagicMock()
        loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
        svc._change_subscription = task
        svc._pubsub_loop = loop

        await svc.close()

        store.close.assert_awaited_once()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class TestWatchWorkerMigrationFlag:
    """The migration-flag probe inside the watch worker (R15, F8).

    Reads through ``KeyValueStore.get_key()`` rather than a
    backend-specific client, so it runs unconditionally regardless of
    ``KV_STORE_TYPE`` -- an etcd deployment's ``get_key()`` simply returns
    ``None`` for a flag it never wrote.
    """

    def _run_watch_sync(self, svc, timeout: float = 10.0) -> None:
        svc._start_watch()
        svc.watch_thread.join(timeout=timeout)

    def test_a_completed_migration_flag_clears_the_cache_on_startup(self):
        """Handles the race where the etcd->Redis migration finishes before
        this process subscribes, so it never sees the invalidation publish."""
        underlying = MagicMock()
        underlying.get_key = AsyncMock(return_value=True)

        store = AsyncMock()
        store.store = underlying
        store.subscribe_changes = AsyncMock(return_value="handle-1")
        svc = _build_service(store, kv_store_type="redis")
        svc.clear_cache = MagicMock()

        self._run_watch_sync(svc)

        underlying.get_key.assert_awaited_with("/migrations/etcd_to_redis")
        # Once for the migration flag, once after the subscription is live.
        assert svc.clear_cache.call_count == 2

    def test_an_unset_migration_flag_only_clears_after_subscribing(self):
        underlying = MagicMock()
        underlying.get_key = AsyncMock(return_value=None)

        store = AsyncMock()
        store.store = underlying
        store.subscribe_changes = AsyncMock(return_value="handle-1")
        svc = _build_service(store, kv_store_type="redis")
        svc.clear_cache = MagicMock()

        self._run_watch_sync(svc)

        assert svc.clear_cache.call_count == 1

    def test_a_failing_migration_probe_does_not_stop_the_subscription(self):
        underlying = MagicMock()
        underlying.get_key = AsyncMock(side_effect=RuntimeError("redis down"))

        store = AsyncMock()
        store.store = underlying
        store.subscribe_changes = AsyncMock(return_value="handle-1")
        svc = _build_service(store, kv_store_type="redis")

        self._run_watch_sync(svc)

        store.subscribe_changes.assert_awaited_once()

    def test_etcd_flag_absent_clears_cache_once(self):
        """The flag is written by the Node.js etcd->Redis migration; an
        etcd deployment's own store never wrote it, so ``get_key()`` returns
        ``None`` and the probe is a no-op rather than clearing the cache
        twice."""
        underlying = MagicMock()
        underlying.get_key = AsyncMock(return_value=None)

        store = AsyncMock()
        store.store = underlying
        store.subscribe_changes = AsyncMock(return_value=99)
        svc = _build_service(store, kv_store_type="etcd")
        svc.clear_cache = MagicMock()

        self._run_watch_sync(svc)

        underlying.get_key.assert_awaited_once_with("/migrations/etcd_to_redis")
        assert svc.clear_cache.call_count == 1


class TestComponentSubscription:
    """R38IDENT-FU-9: on the sandbox plane the change subscription names the component's own keys, which is all its
    etcd role (and its Redis ACL user) may read."""

    def test_a_component_subscribes_to_its_own_document_only(self) -> None:
        store = AsyncMock()
        store.store = None
        store.subscribe_changes = AsyncMock(return_value="handle-1")
        svc = _build_service(store, kv_store_type="etcd")
        svc._component_keys = frozenset({"/services/agentHarness/components/sandboxBroker"})
        svc.clear_cache = MagicMock()
        svc._start_watch()
        svc.watch_thread.join(timeout=10)
        store.subscribe_changes.assert_awaited_once_with(
            svc._invalidation_callback, keys=frozenset({"/services/agentHarness/components/sandboxBroker"})
        )


class TestSetConfigLogging:
    async def test_a_write_logs_at_debug_only(self, caplog) -> None:
        """a caller that writes a key per organisation every pass does not write two INFO lines each time."""
        store = AsyncMock()
        store.create_key = AsyncMock(return_value=True)
        service = _build_service(store)
        caplog.set_level(logging.DEBUG, logger="test-config")
        assert await service.set_config("/services/test/key", {"a": 1}, keep_in_cache=False)
        assert [r for r in caplog.records if "set_config" in r.getMessage() or "Set config" in r.getMessage()]
        assert not [r for r in caplog.records if r.levelno >= logging.INFO]


class TestStartupRefusesBracedKeyNamespace:
    """Every service builds a ConfigurationService first, so a namespace Redis Cluster cannot hash stops the start here with the clear error."""

    def test_a_braced_namespace_stops_the_start(self) -> None:
        with pytest.raises(ValueError, match=r"REDIS_KEY_NAMESPACE=.*curly brace"):
            _build_service(kv_store_type="postgres", extra_env={"REDIS_KEY_NAMESPACE": "{team}"})

    def test_a_plain_namespace_starts(self) -> None:
        assert _build_service(extra_env={"REDIS_KEY_NAMESPACE": "team-a"}) is not None


@pytest.mark.parametrize(("brokers", "host", "port"), [
    ("[fd00::1]:9096,k2:9096", "fd00::1", 9096),
    ("fd00::1", "fd00::1", 9092),
    ("Kafka.example.com:9096", "Kafka.example.com", 9096),
    ("kafka", "kafka", 9092),
])
def test_kafka_env_fallback_reads_ipv6_brokers(monkeypatch: pytest.MonkeyPatch, brokers: str, host: str, port: int) -> None:
    monkeypatch.setenv("KAFKA_BROKERS", brokers)
    service = ConfigurationService.__new__(ConfigurationService)
    config = service._get_env_fallback(config_node_constants.KAFKA.value)
    assert (config["host"], config["port"]) == (host, port)
    assert config["brokers"] == brokers.split(",")


class TestKafkaConfigFromEnv:
    """KAFKA_CONFIG_FROM_ENV: brokers, TLS and login come from the environment as one set, whatever is stored."""

    _STORED = {"brokers": ["old:9092"], "ssl": True, "sasl": {"mechanism": "plain", "username": "u", "password": "p"}}

    async def _read(self, env: dict) -> dict:
        store = AsyncMock()
        store.get_key.return_value = self._STORED
        svc = _build_service(store)
        with patch("app.config.configuration_service.os.getenv", side_effect=lambda k, d=None: env.get(k, d)):
            return await svc.get_config("/services/kafka", use_cache=True)

    async def test_the_environment_replaces_the_stored_set(self) -> None:
        got = await self._read({"KAFKA_CONFIG_FROM_ENV": "true", "KAFKA_BROKERS": "a:9092, b:9092", "KAFKA_SSL": "false"})
        assert (got["brokers"], got["ssl"], got.get("sasl")) == (["a:9092", "b:9092"], False, None)
        login = {"KAFKA_USERNAME": "n", "KAFKA_PASSWORD": "q", "KAFKA_SASL_MECHANISM": "plain"}
        got = await self._read({"KAFKA_CONFIG_FROM_ENV": "true", "KAFKA_BROKERS": "a:9092", "KAFKA_SSL": "true", **login})
        assert (got["ssl"], got["sasl"]) == (True, {"mechanism": "plain", "username": "n", "password": "q"})

    async def test_without_brokers_it_refuses_rather_than_use_the_stored_ones(self) -> None:
        with pytest.raises(ValueError, match="KAFKA_BROKERS"):
            await self._read({"KAFKA_CONFIG_FROM_ENV": "true"})

    @pytest.mark.parametrize(
        "case",
        json.loads((Path(__file__).parents[4] / "nodejs/apps/tests/fixtures/kafka-config-from-env.json").read_text())["cases"],
    )
    async def test_spellings_match_the_node_service(self, case) -> None:
        env = {"KAFKA_BROKERS": "a:9092"} if case["value"] is None else {
            "KAFKA_BROKERS": "a:9092", "KAFKA_CONFIG_FROM_ENV": case["value"]}
        if case["means"] == "refused":
            with pytest.raises(ValueError, match="KAFKA_CONFIG_FROM_ENV"):
                await self._read(env)
        else:
            assert (await self._read(env))["brokers"] == (["a:9092"] if case["means"] == "environment" else ["old:9092"])

    @pytest.mark.parametrize(
        "brokers",
        json.loads((Path(__file__).parents[4] / "nodejs/apps/tests/fixtures/kafka-config-from-env.json").read_text())["brokersRefused"],
    )
    async def test_a_list_without_a_broker_is_refused(self, brokers) -> None:
        with pytest.raises(ValueError, match="KAFKA_BROKERS"):
            await self._read({"KAFKA_CONFIG_FROM_ENV": "true", "KAFKA_BROKERS": brokers})

    async def test_unset_keeps_the_stored_settings(self) -> None:
        assert await self._read({"KAFKA_BROKERS": "a:9092", "KAFKA_SSL": "false"}) == self._STORED
