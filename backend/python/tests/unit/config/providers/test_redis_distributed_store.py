"""Tests for app.config.providers.redis.redis_store — RedisDistributedKeyValueStore."""

import asyncio
import contextlib
import json
import logging
import threading
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest


def _make_store():
    """Create a RedisDistributedKeyValueStore with mocked Redis client."""
    from app.config.providers.redis.redis_store import RedisDistributedKeyValueStore

    store = RedisDistributedKeyValueStore(
        serializer=lambda v: json.dumps(v).encode(),
        deserializer=lambda b: json.loads(b.decode()),
        host="localhost",
        port=6379,
        password="testpass",
        db=0,
        key_prefix="test:kv:",
    )
    return store


def _mock_client(store):
    """Inject a mocked Redis client for the current thread."""
    mock = MagicMock()
    # Make all async methods actually async
    mock.ping = AsyncMock(return_value=True)
    mock.set = AsyncMock(return_value=True)
    mock.get = AsyncMock(return_value=None)
    mock.delete = AsyncMock(return_value=1)
    mock.publish = AsyncMock(return_value=1)
    mock.close = AsyncMock()

    tid = threading.get_ident()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    store._clients[tid] = (mock, loop)
    return mock


class TestBuildKey:
    def test_basic(self):
        store = _make_store()
        assert store._build_key("mykey") == "test:kv:mykey"

    def test_empty_key(self):
        store = _make_store()
        assert store._build_key("") == "test:kv:"

    def test_nested_key(self):
        store = _make_store()
        assert store._build_key("a/b/c") == "test:kv:a/b/c"


class TestStripPrefix:
    def test_strips(self):
        store = _make_store()
        assert store._strip_prefix("test:kv:mykey") == "mykey"

    def test_no_prefix(self):
        store = _make_store()
        assert store._strip_prefix("other:key") == "other:key"

    def test_empty_after_strip(self):
        store = _make_store()
        assert store._strip_prefix("test:kv:") == ""


class TestHealthCheck:
    @pytest.mark.asyncio
    async def test_healthy(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.ping = AsyncMock(return_value=True)
        assert await store.health_check() is True

    @pytest.mark.asyncio
    async def test_unhealthy(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.ping = AsyncMock(side_effect=Exception("connection refused"))
        assert await store.health_check() is False


class TestCreateKey:
    @pytest.mark.asyncio
    async def test_create_with_overwrite(self):
        store = _make_store()
        mock = _mock_client(store)
        result = await store.create_key("key1", {"data": 1})
        assert result is True
        mock.set.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_with_ttl(self):
        store = _make_store()
        mock = _mock_client(store)
        result = await store.create_key("key1", {"data": 1}, ttl=60)
        assert result is True
        mock.set.assert_called_once_with(
            "test:kv:key1", json.dumps({"data": 1}).encode(), ex=60
        )

    @pytest.mark.asyncio
    async def test_create_no_overwrite_key_exists(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.set = AsyncMock(return_value=None)  # nx=True returns None if exists
        result = await store.create_key("key1", {"data": 1}, overwrite=False)
        assert result is False

    @pytest.mark.asyncio
    async def test_create_no_overwrite_new_key(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.set = AsyncMock(return_value=True)
        result = await store.create_key("key1", {"data": 1}, overwrite=False)
        assert result is True

    @pytest.mark.asyncio
    async def test_create_failure_raises(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.set = AsyncMock(side_effect=Exception("redis error"))
        with pytest.raises(ConnectionError):
            await store.create_key("key1", {"data": 1})


class TestUpdateValue:
    @pytest.mark.asyncio
    async def test_update_existing(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.set = AsyncMock(return_value=True)
        await store.update_value("key1", {"data": 2})
        mock.set.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_nonexistent_raises(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.set = AsyncMock(return_value=None)
        with pytest.raises(KeyError):
            await store.update_value("missing_key", {"data": 2})

    @pytest.mark.asyncio
    async def test_update_with_ttl(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.set = AsyncMock(return_value=True)
        await store.update_value("key1", {"data": 2}, ttl=120)
        mock.set.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_failure_raises(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.set = AsyncMock(side_effect=RuntimeError("redis error"))
        with pytest.raises(ConnectionError):
            await store.update_value("key1", {"data": 2})


class TestGetKey:
    @pytest.mark.asyncio
    async def test_get_existing(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.get = AsyncMock(return_value=json.dumps({"data": 1}).encode())
        result = await store.get_key("key1")
        assert result == {"data": 1}

    @pytest.mark.asyncio
    async def test_get_nonexistent(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.get = AsyncMock(return_value=None)
        result = await store.get_key("missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_deserialization_error(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.get = AsyncMock(return_value=b"not valid json")
        result = await store.get_key("badkey")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_deserialization_error_raises_when_asked(self):
        """A stored value that cannot be read is not an absent key. For a
        strict reader -- the collection manifest on a delete path -- None here
        reads as "no collections", and the delete drops mappings it never
        deleted points for."""
        store = _make_store()
        mock = _mock_client(store)
        mock.get = AsyncMock(return_value=b"not valid json")
        with pytest.raises(ConnectionError):
            await store.get_key("badkey", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_absent_key_is_none_even_when_asked(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.get = AsyncMock(return_value=None)
        assert await store.get_key("missing", raise_on_error=True) is None

    @pytest.mark.asyncio
    async def test_get_failure_raises(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.get = AsyncMock(side_effect=Exception("redis error"))
        with pytest.raises(ConnectionError):
            await store.get_key("key1")


class TestDeleteKey:
    @pytest.mark.asyncio
    async def test_delete_existing(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.delete = AsyncMock(return_value=1)
        result = await store.delete_key("key1")
        assert result is True

    @pytest.mark.asyncio
    async def test_delete_nonexistent(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.delete = AsyncMock(return_value=0)
        result = await store.delete_key("missing")
        assert result is False

    @pytest.mark.asyncio
    async def test_delete_failure_raises(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.delete = AsyncMock(side_effect=Exception("redis error"))
        with pytest.raises(ConnectionError):
            await store.delete_key("key1")


class TestGetAllKeys:
    @pytest.mark.asyncio
    async def test_returns_keys(self):
        store = _make_store()
        mock = _mock_client(store)

        async def fake_scan(*args, **kwargs):
            for k in [b"test:kv:key1", b"test:kv:key2"]:
                yield k

        mock.scan_iter = fake_scan
        keys = await store.get_all_keys()
        assert sorted(keys) == ["key1", "key2"]

    @pytest.mark.asyncio
    async def test_empty_keys(self):
        store = _make_store()
        mock = _mock_client(store)

        async def empty_scan(*args, **kwargs):
            return
            yield  # make it a generator

        mock.scan_iter = empty_scan
        keys = await store.get_all_keys()
        assert keys == []


class TestWatchKey:
    @pytest.mark.asyncio
    async def test_watch_registers_callback(self):
        store = _make_store()
        _mock_client(store)
        callback = MagicMock()
        watch_id = await store.watch_key("mykey", callback)
        assert watch_id is not None
        assert "mykey" in store._watchers
        store._watchers.clear()

    @pytest.mark.asyncio
    async def test_watch_with_custom_id(self):
        store = _make_store()
        _mock_client(store)
        callback = MagicMock()
        watch_id = await store.watch_key("mykey", callback, watch_id="custom123")
        assert watch_id == "custom123"
        store._watchers.clear()


class TestCancelWatch:
    @pytest.mark.asyncio
    async def test_cancel_existing_watch(self):
        store = _make_store()
        _mock_client(store)
        callback = MagicMock()
        watch_id = await store.watch_key("mykey", callback)
        await store.cancel_watch("mykey", watch_id)
        assert "mykey" not in store._watchers

    @pytest.mark.asyncio
    async def test_cancel_nonexistent_watch(self):
        store = _make_store()
        _mock_client(store)
        # Should not raise
        await store.cancel_watch("nonexistent", "fake_id")


class TestNotifyWatchers:
    @pytest.mark.asyncio
    async def test_notifies_callback(self):
        store = _make_store()
        _mock_client(store)
        callback = MagicMock()
        await store.watch_key("mykey", callback)
        await store._notify_watchers("mykey", {"updated": True})
        callback.assert_called_once_with({"updated": True})
        store._watchers.clear()

    @pytest.mark.asyncio
    async def test_notify_no_watchers(self):
        store = _make_store()
        _mock_client(store)
        # Should not raise
        await store._notify_watchers("nokey", "value")

    @pytest.mark.asyncio
    async def test_callback_error_handled(self):
        store = _make_store()
        _mock_client(store)
        callback = MagicMock(side_effect=ValueError("callback error"))
        await store.watch_key("mykey", callback)
        # Should not raise
        await store._notify_watchers("mykey", "value")
        store._watchers.clear()


class TestListKeysInDirectory:
    @pytest.mark.asyncio
    async def test_list_keys(self):
        store = _make_store()
        mock = _mock_client(store)

        async def fake_scan(*args, **kwargs):
            for k in [b"test:kv:dir/key1", b"test:kv:dir/key2"]:
                yield k

        mock.scan_iter = fake_scan
        keys = await store.list_keys_in_directory("dir")
        assert sorted(keys) == ["dir/key1", "dir/key2"]

    @pytest.mark.asyncio
    async def test_list_with_trailing_slash(self):
        store = _make_store()
        mock = _mock_client(store)

        async def fake_scan(*args, **kwargs):
            return
            yield

        mock.scan_iter = fake_scan
        keys = await store.list_keys_in_directory("dir/")
        assert keys == []


class TestPublishCacheInvalidation:
    """PUBLISH is issued through `IRedisConnectionProvider.publish()`, not the
    command client -- async RedisCluster has no `.publish()` (R13)."""

    @pytest.mark.asyncio
    async def test_publish_success(self):
        store = _make_store()
        client = _mock_client(store)
        store._provider.publish = AsyncMock(return_value=1)
        await store.publish_cache_invalidation("mykey")
        store._provider.publish.assert_awaited_once_with(
            store._invalidation_channel(), "mykey"
        )
        client.publish.assert_not_called()

    @pytest.mark.asyncio
    async def test_publish_retries_on_failure(self):
        store = _make_store()
        _mock_client(store)
        store._provider.publish = AsyncMock(side_effect=Exception("pub fail"))
        # Should not raise, logs error after retries
        await store.publish_cache_invalidation("mykey")
        assert store._provider.publish.await_count == 3  # max_retries


class TestClose:
    @pytest.mark.asyncio
    async def test_close_cleans_up(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.close = AsyncMock()
        await store.close()
        assert store._is_closing is True
        assert len(store._clients) == 0
        mock.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_with_watchers(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.close = AsyncMock()
        store._watchers["key1"] = [(MagicMock(), "w1")]
        await store.close()
        assert len(store._watchers) == 0

    @pytest.mark.asyncio
    async def test_close_handles_client_error(self):
        store = _make_store()
        mock = _mock_client(store)
        mock.close = AsyncMock(side_effect=Exception("close error"))
        # Should not raise
        await store.close()

    @staticmethod
    @contextlib.contextmanager
    def _loop_in_another_thread() -> Iterator[tuple[asyncio.AbstractEventLoop, threading.Thread]]:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        running = threading.Event()
        loop.call_soon_threadsafe(running.set)
        assert running.wait(5)
        try:
            yield loop, thread
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(5)
            loop.close()

    @pytest.mark.asyncio
    async def test_a_client_of_another_running_loop_is_closed_on_that_loop(self) -> None:
        store = _make_store()
        closed_on = []

        async def close() -> None:
            closed_on.append(asyncio.get_running_loop())

        with self._loop_in_another_thread() as (loop, thread):
            store._clients[thread.ident] = (MagicMock(close=close), loop)
            await store.close()
            assert closed_on == [loop]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("in_cleanup", [False, True])
    async def test_a_close_the_other_loop_cancels_does_not_end_the_callers_close(self, in_cleanup: bool) -> None:
        store = _make_store()

        async def close() -> None:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        with self._loop_in_another_thread() as (loop, thread):
            store._clients[thread.ident] = (MagicMock(close=close), loop)
            own = _mock_client(store)

            async def caller() -> None:
                try:
                    if in_cleanup:  # already cancelled once when it closes the store
                        asyncio.current_task().cancel()
                        await asyncio.sleep(0)
                finally:
                    await store.close()

            await asyncio.gather(asyncio.create_task(caller()), return_exceptions=True)
        own.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_cancellation_pending_when_the_close_starts_is_not_swallowed(self) -> None:
        store = _make_store()

        async def close() -> None:
            await asyncio.sleep(0)

        async def caller() -> None:
            asyncio.current_task().cancel()
            await store.close()

        with self._loop_in_another_thread() as (loop, thread):
            store._clients[thread.ident] = (MagicMock(close=close), loop)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(caller())
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(asyncio.sleep(0.01), loop))  # let it end there

    @pytest.mark.asyncio
    async def test_a_cancelled_caller_stays_cancelled(self) -> None:
        store = _make_store()
        started, ended = threading.Event(), threading.Event()

        async def close() -> None:
            started.set()
            try:
                await asyncio.sleep(60)
            finally:
                ended.set()

        with self._loop_in_another_thread() as (loop, thread):
            store._clients[thread.ident] = (MagicMock(close=close), loop)
            closing = asyncio.create_task(store.close())
            assert await asyncio.to_thread(started.wait, 5)
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            assert await asyncio.to_thread(ended.wait, 5), "the close on the other loop is cancelled too"

    @pytest.mark.asyncio
    async def test_a_client_whose_loop_has_stopped_is_dropped_without_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        store = _make_store()
        loop = asyncio.new_event_loop()
        loop.close()
        client = MagicMock(close=AsyncMock(side_effect=RuntimeError("Event loop is closed")))
        store._clients[1] = (client, loop)
        with caplog.at_level(logging.WARNING):
            await store.close()
        client.close.assert_not_called()
        assert store._clients == {} and not caplog.records

    @pytest.mark.asyncio
    async def test_a_busy_loop_does_not_hold_up_the_close_and_the_other_clients_are_still_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.config.providers.redis.redis_store._CLOSE_ELSEWHERE_TIMEOUT_S", 0.05)
        store = _make_store()
        release = threading.Event()
        with self._loop_in_another_thread() as (loop, thread):
            loop.call_soon_threadsafe(release.wait, 10)
            store._clients[thread.ident] = (MagicMock(close=AsyncMock()), loop)
            own = _mock_client(store)
            try:
                await asyncio.wait_for(store.close(), 5)
                assert not release.is_set()
            finally:
                release.set()
        own.close.assert_awaited_once()


class TestClientProperty:
    def test_client_property(self):
        store = _make_store()
        with patch.object(store, "_get_client", return_value=MagicMock()) as mock_get:
            client = store.client
            mock_get.assert_called_once()
            assert client is not None
