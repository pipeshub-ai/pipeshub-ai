"""Unit tests for app.services.redis.standalone_provider.StandaloneRedisProvider."""

import asyncio
import gc
import ssl
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.asyncio import BlockingConnectionPool
from redis.asyncio.connection import SSLConnection

from app.services.redis.config import ClientOptions, RedisConnectionConfig
from app.services.redis.standalone_provider import StandaloneRedisProvider


def _config(**overrides) -> RedisConnectionConfig:
    base = RedisConnectionConfig(host="localhost", port=6379)
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def _conn_kwargs(mock_redis_cls) -> dict:
    """What every connection of the client's pool is opened with."""
    return mock_redis_cls.call_args.kwargs["connection_pool"].connection_kwargs


@pytest.fixture
def mock_redis_cls():
    with patch("app.services.redis.standalone_provider.Redis") as mock_cls:
        mock_cls.side_effect = lambda **kwargs: MagicMock(**{"aclose": AsyncMock()})
        yield mock_cls


class TestRespProtocol:
    """redis-py 6+ defaults to RESP3, which returns FT.SEARCH / FT.INFO /
    XREAD replies as maps. The vector store and streams code parse the RESP2
    arrays, so every client the provider builds must ask for protocol 2."""

    @pytest.mark.parametrize("blocking", [False, True])
    def test_the_real_client_is_built_for_resp2(self, blocking: bool) -> None:
        client = StandaloneRedisProvider(_config()).create_client(
            ClientOptions(blocking=blocking)
        )
        assert client.connection_pool.connection_kwargs["protocol"] == 2


class TestCreateClient:
    def test_create_client_returns_fresh_instance_each_time(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        c1 = provider.create_client()
        c2 = provider.create_client()
        assert c1 is not c2
        assert mock_redis_cls.call_count == 2

    def test_create_client_passes_decode_responses_and_pool_options(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        provider.create_client(ClientOptions(decode_responses=False, max_connections=25))

        assert _conn_kwargs(mock_redis_cls)["decode_responses"] is False

    def test_blocking_option_uses_blocking_connection_pool(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        with patch(
            "app.services.redis.standalone_provider.BlockingConnectionPool"
        ) as mock_pool_cls:
            mock_pool_cls.return_value = MagicMock()
            provider.create_client(ClientOptions(blocking=True))

        mock_pool_cls.assert_called_once()
        kwargs = mock_redis_cls.call_args.kwargs
        assert "connection_pool" in kwargs

    async def test_a_shared_client_queues_on_redis_py_s_pool_size(self) -> None:
        """redis-py's own pool raises MaxConnectionsError the moment it is full, which
        failed every caller of a shared client during one caller's burst."""
        client = StandaloneRedisProvider(_config()).create_client()
        pool = client.connection_pool
        assert isinstance(pool, BlockingConnectionPool)
        assert (pool.max_connections, pool.timeout) == (100, 5.0)
        assert client.auto_close_connection_pool is True  # the pool closes with its client
        await client.aclose()

    async def test_a_full_pool_waits_for_a_free_connection(self) -> None:
        client = StandaloneRedisProvider(_config()).create_client(ClientOptions(blocking=True, max_connections=1))
        pool = client.connection_pool
        pool.ensure_connection = AsyncMock()  # no server: only the queueing is under test
        held = await pool.get_connection()
        waiter = asyncio.ensure_future(pool.get_connection())
        await asyncio.sleep(0.05)
        assert not waiter.done()  # queued, not refused
        await pool.release(held)
        assert await waiter is held  # pytest's timeout guards a hang
        await client.aclose()

    async def test_tls_pool_opens_ssl_connections(self) -> None:
        client = StandaloneRedisProvider(_config(tls=True)).create_client()
        assert isinstance(client.connection_pool.make_connection(), SSLConnection)
        await client.aclose()

    async def test_tls_connection_refuses_anything_below_tls_1_2(self) -> None:
        client = StandaloneRedisProvider(_config(tls=True)).create_client()
        connection = client.connection_pool.make_connection()
        assert connection.ssl_context.min_version == ssl.TLSVersion.TLSv1_2
        await client.aclose()

    def test_blocking_pool_waits_as_long_as_asked(self, mock_redis_cls) -> None:
        provider = StandaloneRedisProvider(_config())
        with patch("app.services.redis.standalone_provider.BlockingConnectionPool") as mock_pool_cls:
            provider.create_client(ClientOptions(blocking=True, max_connections=7))
            provider.create_client(ClientOptions(blocking=True, pool_timeout_seconds=2.0))

        first, second = (call.kwargs for call in mock_pool_cls.call_args_list)
        assert (first["timeout"], first["max_connections"]) == (5.0, 7)
        assert second["timeout"] == 2.0

    @pytest.mark.parametrize("attempts", [0, 1, 3])
    def test_the_requested_retry_attempts_reach_the_client(self, mock_redis_cls, attempts) -> None:
        """A caller that falls back on failure (the lane map) asks for fewer
        retries than the default three; nothing else changes."""
        provider = StandaloneRedisProvider(_config())
        provider.create_client(ClientOptions(retry_attempts=attempts))

        assert _conn_kwargs(mock_redis_cls)["retry"]._retries == attempts

    def test_three_retries_unless_asked_otherwise(self, mock_redis_cls) -> None:
        provider = StandaloneRedisProvider(_config())
        provider.create_client()

        assert _conn_kwargs(mock_redis_cls)["retry"]._retries == 3

    def test_tls_sets_ssl_kwargs(self, mock_redis_cls):
        provider = StandaloneRedisProvider(
            _config(tls=True, tls_reject_unauthorized=False, tls_ca_path="/ca.pem")
        )
        provider.create_client()

        pool = mock_redis_cls.call_args.kwargs["connection_pool"]
        kwargs = pool.connection_kwargs
        assert pool.connection_class is SSLConnection
        assert "ssl" not in kwargs  # a pool passes it to the connection, which refuses it
        assert kwargs["ssl_cert_reqs"] is None
        assert kwargs["ssl_ca_certs"] == "/ca.pem"

    def test_username_and_password_forwarded(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config(username="u", password="p"))
        provider.create_client()

        kwargs = _conn_kwargs(mock_redis_cls)
        assert kwargs["username"] == "u"
        assert kwargs["password"] == "p"


class TestGetClientPerLoopCaching:
    @pytest.mark.asyncio
    async def test_same_loop_returns_cached_client(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        c1 = provider.get_client()
        c2 = provider.get_client()
        assert c1 is c2
        assert mock_redis_cls.call_count == 1

    def test_no_running_loop_still_creates_client(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        client = provider.get_client()
        assert client is not None

    @pytest.mark.asyncio
    async def test_stale_client_bound_to_closed_loop_is_replaced(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        first = provider.get_client()

        # Simulate the loop this client was bound to having since closed.
        thread_id = list(provider._clients.keys())[0]
        client, _ = provider._clients[thread_id]
        fake_closed_loop = MagicMock()
        fake_closed_loop.is_closed.return_value = True
        provider._clients[thread_id] = (client, fake_closed_loop)

        second = provider.get_client()
        assert second is not first
        assert mock_redis_cls.call_count == 2


class TestCreatePubsubClient:
    def test_uses_blocking_options(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        with patch.object(provider, "create_client", wraps=provider.create_client) as spy:
            provider.create_pubsub_client()
        options_arg = spy.call_args[0][0]
        assert options_arg.blocking is True


class TestPublish:
    @pytest.mark.asyncio
    async def test_delegates_to_the_shared_clients_publish(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        fake_client = MagicMock()
        fake_client.publish = AsyncMock(return_value=1)
        with patch.object(provider, "get_client", return_value=fake_client):
            receivers = await provider.publish("chan", "payload")

        assert receivers == 1
        fake_client.publish.assert_awaited_once_with("chan", "payload")


class TestScanKeys:
    @pytest.mark.asyncio
    async def test_decodes_bytes_keys(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        fake_client = MagicMock()

        async def _scan_iter(match, count):
            for k in [b"key:1", "key:2"]:
                yield k

        fake_client.scan_iter = _scan_iter
        with patch.object(provider, "get_client", return_value=fake_client):
            keys = [k async for k in provider.scan_keys("key:*")]

        assert keys == ["key:1", "key:2"]


class TestLoadScript:
    @pytest.mark.asyncio
    async def test_decodes_sha_bytes(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        fake_client = MagicMock()
        fake_client.script_load = AsyncMock(return_value=b"deadbeef")
        with patch.object(provider, "get_client", return_value=fake_client):
            sha = await provider.load_script("return 1")

        assert sha == "deadbeef"


class TestKeySlot:
    def test_always_zero(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        assert provider.key_slot("any-key") == 0
        assert provider.key_slot("{tag}other-key") == 0


class TestConnectionUrl:
    def test_plain_no_auth(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config(host="h", port=1234, db=2))
        assert provider.connection_url() == "redis://h:1234/2"

    def test_password_only(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config(host="h", port=1234, password="pw"))
        assert provider.connection_url() == "redis://:pw@h:1234/0"

    def test_username_and_password(self, mock_redis_cls):
        provider = StandaloneRedisProvider(
            _config(host="h", port=1234, username="u", password="pw")
        )
        assert provider.connection_url() == "redis://u:pw@h:1234/0"

    def test_tls_uses_rediss_scheme(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config(host="h", port=1234, tls=True))
        assert provider.connection_url().startswith("rediss://")

    def test_password_with_reserved_characters_is_percent_encoded(self, mock_redis_cls):
        provider = StandaloneRedisProvider(
            _config(host="h", port=1234, username="u@1", password="p@ss:w/rd#1")
        )
        url = provider.connection_url()
        # Un-encoded '@'/'/'/'#' in the credentials would otherwise be
        # mistaken for the authority separator, path, or fragment delimiter.
        assert url == "redis://u%401:p%40ss%3Aw%2Frd%231@h:1234/0"


class TestPing:
    @pytest.mark.asyncio
    async def test_true_when_client_pings_successfully(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        fake_client = MagicMock()
        fake_client.ping = AsyncMock(return_value=True)
        with patch.object(provider, "get_client", return_value=fake_client):
            assert await provider.ping() is True

    @pytest.mark.asyncio
    async def test_false_on_exception(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        fake_client = MagicMock()
        fake_client.ping = AsyncMock(side_effect=ConnectionError("down"))
        with patch.object(provider, "get_client", return_value=fake_client):
            assert await provider.ping() is False


class TestClose:
    @pytest.mark.asyncio
    async def test_closes_every_created_client(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        c1 = provider.create_client()
        c2 = provider.create_client()

        await provider.close()

        c1.aclose.assert_awaited_once()
        c2.aclose.assert_awaited_once()
        assert len(provider._created_clients) == 0
        assert provider._clients == {}

    @pytest.mark.asyncio
    async def test_one_failing_close_does_not_block_the_rest(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        c1 = provider.create_client()
        c1.aclose = AsyncMock(side_effect=RuntimeError("boom"))
        c2 = provider.create_client()

        await provider.close()

        c2.aclose.assert_awaited_once()


class TestCallerOwnedClients:
    """A caller that creates its own client, closes it and drops it (a check run on every pass) must not leave it
    held by the provider: each one kept about 25 KB for the life of the process."""

    @pytest.mark.asyncio
    async def test_dropped_clients_are_not_kept(self) -> None:
        provider = StandaloneRedisProvider(_config())
        for _ in range(200):
            client = provider.create_client(ClientOptions(decode_responses=True))
            await client.aclose()
        del client
        gc.collect()

        assert len(provider._created_clients) == 0

    @pytest.mark.asyncio
    async def test_a_client_still_held_is_closed_by_close(self) -> None:
        provider = StandaloneRedisProvider(_config())
        kept = provider.create_client()
        with patch.object(kept, "aclose", AsyncMock()) as aclose:
            gc.collect()
            await provider.close()
        aclose.assert_awaited_once()


class TestModeAndCluster:
    def test_is_cluster_false(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        assert provider.is_cluster is False

    def test_mode_is_standalone(self, mock_redis_cls):
        provider = StandaloneRedisProvider(_config())
        assert provider.mode == "standalone"


class TestDbDeprecationWarning:
    def test_warns_when_db_is_set(self, mock_redis_cls):
        with patch("app.services.redis.standalone_provider.logger") as mock_logger:
            StandaloneRedisProvider(_config(db=1))
            mock_logger.warning.assert_called_once()

    def test_no_warning_when_db_is_zero(self, mock_redis_cls):
        with patch("app.services.redis.standalone_provider.logger") as mock_logger:
            StandaloneRedisProvider(_config(db=0))
            mock_logger.warning.assert_not_called()
