"""A read that was in flight when its key was invalidated must not put the old value back in the cache.

``get_config`` caches what it read after its await. An invalidation (another process saved the key, or this one did)
only drops the entry that exists at that moment, so a slow read that started before the save would re-cache the old
value with a fresh timestamp, and every cached read would serve it until the next save or ``max_age_seconds``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

KEY = "/services/aiModels"
OLD = {"aiMode": {"mode": "cloud"}}
NEW = {"aiMode": {"mode": "cpu"}}


def _service(store: AsyncMock) -> ConfigurationService:
    with (
        patch("app.config.configuration_service.os.getenv") as getenv,
        patch("app.config.configuration_service.EncryptionService.get_instance") as enc,
    ):
        getenv.side_effect = lambda key, default=None: {"SECRET_KEY": "test-secret", "KV_STORE_TYPE": "redis"}.get(
            key, default
        )
        enc.return_value = MagicMock()
        from app.config.configuration_service import ConfigurationService

        with patch.object(ConfigurationService, "_start_watch"):
            return ConfigurationService(logger=logging.getLogger("test-config-generation"), key_value_store=store)


class _SlowStore:
    """``get_key`` answers OLD for the first read, after ``release`` is set; NEW afterwards."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.reads = 0

    async def get_key(self, key: str, **_: object) -> object:
        self.reads += 1
        if self.reads == 1:
            self.started.set()
            await self.release.wait()
            return OLD
        return NEW


async def _slow_read_across(invalidate) -> tuple[object, object, int]:
    slow = _SlowStore()
    store = AsyncMock()
    store.get_key = slow.get_key
    svc = _service(store)
    in_flight = asyncio.ensure_future(svc.get_config(KEY, use_cache=True))
    await slow.started.wait()
    invalidate(svc)
    slow.release.set()
    first = await in_flight
    second = await svc.get_config(KEY, use_cache=True)
    return first, second, slow.reads


@pytest.mark.asyncio
async def test_a_read_in_flight_across_a_change_notification_is_returned_but_not_cached() -> None:
    first, second, reads = await _slow_read_across(lambda svc: svc._invalidation_callback(KEY))
    assert first == OLD  # the caller still gets what it read
    assert second == NEW  # the next cached read goes back to the store
    assert reads == 2


@pytest.mark.asyncio
async def test_a_read_in_flight_across_clear_all_is_not_cached() -> None:
    first, second, _ = await _slow_read_across(lambda svc: svc._invalidation_callback("__CLEAR_ALL__"))
    assert (first, second) == (OLD, NEW)


@pytest.mark.asyncio
async def test_a_read_in_flight_across_a_local_delete_is_not_cached() -> None:
    first, second, _ = await _slow_read_across(lambda svc: svc._evict(KEY))
    assert (first, second) == (OLD, NEW)


@pytest.mark.asyncio
async def test_an_invalidation_of_another_key_does_not_stop_caching() -> None:
    first, second, reads = await _slow_read_across(lambda svc: svc._invalidation_callback("/services/other"))
    assert (first, second, reads) == (OLD, OLD, 1)


@pytest.mark.asyncio
async def test_a_read_that_starts_after_the_invalidation_is_cached() -> None:
    store = AsyncMock()
    store.get_key = AsyncMock(side_effect=[NEW, {"never": "read"}])
    svc = _service(store)
    svc._invalidation_callback(KEY)
    assert await svc.get_config(KEY, use_cache=True) == NEW
    assert await svc.get_config(KEY, use_cache=True) == NEW
    assert store.get_key.await_count == 1


@pytest.mark.asyncio
async def test_a_read_in_flight_across_a_local_uncached_save_is_not_cached() -> None:
    """``set_config(keep_in_cache=False)`` drops the cached copy; a read that started before the save must not put
    the old value back."""
    slow = _SlowStore()
    store = AsyncMock()
    store.get_key = slow.get_key
    store.create_key = AsyncMock(return_value=True)
    store.publish_change = AsyncMock()
    svc = _service(store)
    in_flight = asyncio.ensure_future(svc.get_config(KEY, use_cache=True))
    await slow.started.wait()
    assert await svc.set_config(KEY, NEW, keep_in_cache=False)
    slow.release.set()
    assert await in_flight == OLD
    assert await svc.get_config(KEY, use_cache=True) == NEW


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
async def test_a_slow_read_is_stamped_at_its_start() -> None:
    """A read that began before a save whose change notification was lost, and that took 40 s, holds a value 40 s
    old. Stamped when it finished, ``max_age_seconds=30`` would serve it for 30 s more: 70 s of staleness."""
    clock = _Clock()
    slow = _SlowStore()
    store = AsyncMock()
    store.get_key = slow.get_key
    with patch("app.config.configuration_service.time.monotonic", clock):
        svc = _service(store)
        in_flight = asyncio.ensure_future(svc.get_config(KEY, use_cache=True, max_age_seconds=30))
        await slow.started.wait()
        clock.now += 40  # the save lands now, unannounced; the store answers what it read before it
        slow.release.set()
        assert await in_flight == OLD
        clock.now += 1
        assert await svc.get_config(KEY, use_cache=True, max_age_seconds=30) == NEW
        assert slow.reads == 2


@pytest.mark.asyncio
async def test_a_quick_read_is_still_served_from_the_cache_within_its_age() -> None:
    clock = _Clock()
    store = AsyncMock()
    store.get_key = AsyncMock(side_effect=[OLD, {"never": "read"}])
    with patch("app.config.configuration_service.time.monotonic", clock):
        svc = _service(store)
        assert await svc.get_config(KEY, use_cache=True, max_age_seconds=30) == OLD
        clock.now += 29
        assert await svc.get_config(KEY, use_cache=True, max_age_seconds=30) == OLD
        assert svc.cached_at(KEY) == 1000.0  # a cache hit is as old as the read that fetched it
    assert store.get_key.await_count == 1


# --- whether the change subscription is delivering ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_heartbeat_the_subscription_delivers_marks_the_feed_seen() -> None:
    store = AsyncMock()
    svc = _service(store)

    published: list[str] = []

    async def publish_change(key: str) -> None:
        published.append(key)
        svc._invalidation_callback(key)  # a store whose subscription delivers what is published

    store.publish_change = store.publish_heartbeat = publish_change
    assert svc.change_feed_seen_at() is None
    await svc.publish_change_heartbeat()
    seen = svc.change_feed_seen_at()
    assert seen is not None
    from app.config.configuration_service import CHANGE_HEARTBEAT_KEY

    assert published == [CHANGE_HEARTBEAT_KEY]


@pytest.mark.asyncio
async def test_a_store_that_notifies_no_one_never_marks_the_feed_seen() -> None:
    store = AsyncMock()
    store.publish_change = AsyncMock(return_value=None)
    svc = _service(store)
    await svc.publish_change_heartbeat()
    assert svc.change_feed_seen_at() is None


@pytest.mark.asyncio
async def test_a_failed_heartbeat_publish_does_not_raise() -> None:
    store = AsyncMock()
    store.publish_change = AsyncMock(side_effect=ConnectionError("down"))
    svc = _service(store)
    await svc.publish_change_heartbeat()
    assert svc.change_feed_seen_at() is None


@pytest.mark.asyncio
async def test_a_heartbeat_does_not_invalidate_other_keys() -> None:
    """Through the real publisher: a heartbeat that sent a cached key would drop it from every process's cache."""
    store = AsyncMock()
    store.get_key = AsyncMock(return_value=OLD)
    svc = _service(store)

    async def publish_change(key: str) -> None:
        svc._invalidation_callback(key)

    store.publish_change = store.publish_heartbeat = publish_change
    await svc.get_config(KEY, use_cache=True)
    await svc.publish_change_heartbeat()
    assert svc.change_feed_seen_at() is not None
    await svc.get_config(KEY, use_cache=True)
    assert store.get_key.await_count == 1


@pytest.mark.asyncio
async def test_recording_reads_names_every_key_asked_for_in_its_context_cache_hits_included() -> None:
    from app.config.configuration_service import recording_reads

    store = AsyncMock()
    store.get_key = AsyncMock(return_value=OLD)
    svc = _service(store)
    await svc.get_config(KEY, use_cache=True)

    async def read_elsewhere() -> None:
        await svc.get_config("/services/other")

    with recording_reads() as keys:
        await svc.get_config(KEY, use_cache=True)  # a cache hit
        await svc.get_config("/services/platform/settings", default={})
        await asyncio.create_task(read_elsewhere())  # a task started here records here too
    await svc.get_config("/services/after")

    assert keys == {KEY, "/services/platform/settings", "/services/other"}
