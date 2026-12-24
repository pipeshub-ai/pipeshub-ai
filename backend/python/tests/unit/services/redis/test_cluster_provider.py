"""Unit tests for app.services.redis.cluster_provider.ClusterRedisProvider."""

import gc
import ssl
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.redis.cluster_provider import ClusterRedisProvider
from app.services.redis.config import ClientOptions, RedisConnectionConfig


def _config(**overrides) -> RedisConnectionConfig:
    base = RedisConnectionConfig(host="localhost", port=6379)
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


@pytest.fixture
def mock_cluster_cls():
    with patch("app.services.redis.cluster_provider._InitializedCluster") as mock_cls:
        mock_cls.side_effect = lambda **kwargs: MagicMock(**{"aclose": AsyncMock()})
        yield mock_cls


class TestStartupNodes:
    def test_uses_cluster_endpoints_when_set(self, mock_cluster_cls):
        provider = ClusterRedisProvider(
            _config(cluster_endpoints=["n1:7000", "n2:7001"])
        )
        provider.create_client()

        nodes = mock_cluster_cls.call_args.kwargs["startup_nodes"]
        assert len(nodes) == 2

    def test_falls_back_to_host_port_when_no_endpoints(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config(host="h", port=7000, cluster_endpoints=[]))
        provider.create_client()

        nodes = mock_cluster_cls.call_args.kwargs["startup_nodes"]
        assert len(nodes) == 1


class TestCreateClient:
    def test_read_from_replicas_when_scale_reads_slave_or_all(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config(scale_reads="all"))
        provider.create_client()
        assert mock_cluster_cls.call_args.kwargs["read_from_replicas"] is True

    def test_no_read_from_replicas_when_scale_reads_master(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config(scale_reads="master"))
        provider.create_client()
        assert mock_cluster_cls.call_args.kwargs["read_from_replicas"] is False

    def test_requires_full_coverage_always_true(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        provider.create_client()
        assert mock_cluster_cls.call_args.kwargs["require_full_coverage"] is True

    @pytest.mark.parametrize("blocking", [False, True])
    def test_never_forwards_a_per_node_connection_cap(self, mock_cluster_cls, blocking):
        # RedisCluster's per-node pool raises MaxConnectionsError the instant
        # the cap is hit instead of queueing like standalone's
        # BlockingConnectionPool, so a small max_connections turned the
        # indexing worker's concurrent config reads into hard failures.
        provider = ClusterRedisProvider(_config())
        provider.create_client(ClientOptions(blocking=blocking, max_connections=10))
        assert mock_cluster_cls.call_args.kwargs["max_connections"] >= 2**31

    def test_the_real_cluster_client_has_no_practical_per_node_cap(self) -> None:
        # redis-py 6+ defaults RedisCluster to 100 connections per node, below
        # the indexing worker's fan-out; the provider must not inherit that.
        from redis.asyncio.cluster import RedisCluster

        kwargs = ClusterRedisProvider(_config())._client_kwargs(ClientOptions(max_connections=10))
        client = RedisCluster(**kwargs)
        assert client.connection_kwargs["max_connections"] >= 2**31

    def test_the_requested_retry_attempts_reach_the_client(self, mock_cluster_cls) -> None:
        provider = ClusterRedisProvider(_config())
        provider.create_client(ClientOptions(retry_attempts=1))

        kwargs = mock_cluster_cls.call_args.kwargs
        assert (kwargs["cluster_error_retry_attempts"], kwargs["retry"]._retries) == (1, 1)

    def test_the_pipeline_loop_needs_one_attempt_but_zero_retries_are_honoured(
        self, mock_cluster_cls
    ) -> None:
        provider = ClusterRedisProvider(_config())
        provider.create_client(ClientOptions(retry_attempts=0))

        kwargs = mock_cluster_cls.call_args.kwargs
        # The pipeline's loop count stays at one (with none it never sends); the connection retry is the zero that was asked for.
        assert (kwargs["cluster_error_retry_attempts"], kwargs["retry"]._retries) == (1, 0)

    @pytest.mark.parametrize("attempts", [0, 1, 3])
    def test_the_real_cluster_client_accepts_these_options(self, attempts: int) -> None:
        """The mocked tests above cannot tell whether redis-py takes these
        keyword arguments; building the real client (it connects lazily) can.
        Later redis-py releases removed ``connection_error_retry_attempts``,
        and an argument RedisCluster does not know raises TypeError here."""
        from redis.asyncio.cluster import RedisCluster

        provider = ClusterRedisProvider(_config(cluster_endpoints=["127.0.0.1:1"]))
        kwargs = provider._client_kwargs(ClientOptions(retry_attempts=attempts))

        client = RedisCluster(**kwargs)

        assert client.retry is kwargs["retry"]
        assert client.retry._retries == attempts

    def test_every_option_is_one_the_installed_redis_cluster_takes(self) -> None:
        import inspect

        from redis.asyncio.cluster import RedisCluster

        provider = ClusterRedisProvider(
            _config(
                cluster_endpoints=["127.0.0.1:1"],
                username="u",
                password="p",
                tls=True,
                tls_ca_path="/ca.pem",
                nat_map={"10.0.0.1:7000": ("127.0.0.1", 7000)},
            )
        )
        accepted = inspect.signature(RedisCluster.__init__).parameters

        assert set(provider._client_kwargs(ClientOptions())) - set(accepted) == set()

    def test_tls_refuses_anything_below_tls_1_2(self) -> None:
        provider = ClusterRedisProvider(_config(cluster_endpoints=["127.0.0.1:1"], tls=True))

        assert provider._client_kwargs(ClientOptions())["ssl_min_version"] == ssl.TLSVersion.TLSv1_2

    def test_three_retries_unless_asked_otherwise(self, mock_cluster_cls) -> None:
        provider = ClusterRedisProvider(_config())
        provider.create_client()

        kwargs = mock_cluster_cls.call_args.kwargs
        assert (kwargs["cluster_error_retry_attempts"], kwargs["retry"]._retries) == (3, 3)

    def test_fresh_instance_each_call(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        c1 = provider.create_client()
        c2 = provider.create_client()
        assert c1 is not c2


class TestNatMap:
    """`nat_map` (F3, `REDIS_CLUSTER_NAT_MAP`) must reach `RedisCluster` as
    the `address_remap` callable redis-py 5.x expects -- Kubernetes-fronted
    self-hosted clusters and MemoryDB's private-VPC addressing both need
    this, not just MemoryDB."""

    def test_address_remap_is_forwarded_when_nat_map_is_set(self, mock_cluster_cls):
        nat_map = {"10.0.0.1:6379": ("public.example.com", 6379)}
        provider = ClusterRedisProvider(_config(nat_map=nat_map))
        provider.create_client()

        remap = mock_cluster_cls.call_args.kwargs["address_remap"]
        assert remap(("10.0.0.1", 6379)) == ("public.example.com", 6379)

    def test_address_remap_passes_through_unmapped_addresses(self, mock_cluster_cls):
        nat_map = {"10.0.0.1:6379": ("public.example.com", 6379)}
        provider = ClusterRedisProvider(_config(nat_map=nat_map))
        provider.create_client()

        remap = mock_cluster_cls.call_args.kwargs["address_remap"]
        assert remap(("10.0.0.2", 6379)) == ("10.0.0.2", 6379)

    def test_address_remap_is_absent_when_nat_map_is_unset(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        provider.create_client()

        assert "address_remap" not in mock_cluster_cls.call_args.kwargs


class TestGetClientCaching:
    def test_same_thread_returns_cached_client(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        c1 = provider.get_client()
        c2 = provider.get_client()
        assert c1 is c2
        assert mock_cluster_cls.call_count == 1


class TestCreatePubsubClient:
    """A pub/sub connection must be the caller's alone (R13).

    ``SUBSCRIBE`` puts a connection into subscriber mode where it can no
    longer serve ordinary commands, so handing back
    ``get_default_node().redis_connection`` -- which belongs to the shared
    cluster client -- breaks every other user of that client, and a caller
    that closes it takes the cluster client down with it.
    """

    def test_builds_a_dedicated_connection_to_the_default_node(
        self, mock_cluster_cls, monkeypatch
    ):
        provider = ClusterRedisProvider(_config())
        fake_client = MagicMock()
        fake_node = MagicMock()
        fake_node.host = "10.0.0.7"
        fake_node.port = 7001
        fake_client.get_default_node.return_value = fake_node

        built = []

        def _fake_redis(**kwargs):
            built.append(kwargs)
            return MagicMock(name="dedicated")

        monkeypatch.setattr(
            "app.services.redis.cluster_provider.Redis", _fake_redis
        )
        with patch.object(provider, "get_client", return_value=fake_client):
            result = provider.create_pubsub_client()

        assert result is not fake_node.redis_connection
        assert built[0]["host"] == "10.0.0.7"
        assert built[0]["port"] == 7001
        # A plain node connection, not a cluster one.
        assert "startup_nodes" not in built[0]
        assert "cluster_error_retry_attempts" not in built[0]
        assert "retry" not in built[0]

    def test_falls_back_to_the_configured_endpoint_before_discovery(
        self, mock_cluster_cls, monkeypatch
    ):
        """Topology is not loaded until the client connects, so pub/sub must
        not depend on `get_default_node()` having a result yet."""
        provider = ClusterRedisProvider(_config(cluster_endpoints=["n1:7000"]))
        fake_client = MagicMock()
        fake_client.get_default_node.return_value = None

        built = []
        monkeypatch.setattr(
            "app.services.redis.cluster_provider.Redis",
            lambda **kwargs: built.append(kwargs) or MagicMock(),
        )
        with patch.object(provider, "get_client", return_value=fake_client):
            provider.create_pubsub_client()

        assert built[0]["host"] == "n1"
        assert built[0]["port"] == 7000


class TestScanKeysUsesTheClientsOwnScanIter:
    """`redis.asyncio.cluster.ClusterNode` has no `redis_connection`
    attribute (that is the *sync* client's shape) -- an earlier version of
    `scan_keys` iterated `client.get_primaries()` and read that attribute,
    which raises `AttributeError` on every real cluster client. Verified
    against a live 3-master cluster that `RedisCluster.scan_iter` on the
    client itself already fans out over every primary and merges cursors,
    which is what these tests pin down at the mock level."""

    @pytest.mark.asyncio
    async def test_delegates_to_the_clients_scan_iter(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())

        async def _scan_iter(match, count):
            for k in [b"a1", "b1"]:
                yield k

        fake_client = MagicMock()
        fake_client.scan_iter = _scan_iter
        with patch.object(provider, "get_client", return_value=fake_client):
            keys = [k async for k in provider.scan_keys("*", count=50)]

        assert sorted(keys) == ["a1", "b1"]

    @pytest.mark.asyncio
    async def test_no_matches_yields_no_keys(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())

        async def _scan_iter(match, count):
            return
            yield  # pragma: no cover - makes this an async generator

        fake_client = MagicMock()
        fake_client.scan_iter = _scan_iter
        with patch.object(provider, "get_client", return_value=fake_client):
            keys = [k async for k in provider.scan_keys("*")]
        assert keys == []


class TestLoadScriptUsesTheClientsOwnScriptLoad:
    """redis-py's async `RedisCluster.script_load` already special-cases
    `SCRIPT LOAD` as an all-primaries command (verified against a live
    3-master cluster: a script loaded once `evalsha`'s successfully
    against keys hashing to every node) -- no manual per-node fan-out is
    needed, unlike the now-removed loop over `client.get_primaries()`."""

    @pytest.mark.asyncio
    async def test_delegates_to_the_clients_script_load_and_decodes_the_sha(
        self, mock_cluster_cls
    ):
        provider = ClusterRedisProvider(_config())
        fake_client = MagicMock()
        fake_client.script_load = AsyncMock(return_value=b"sha1")
        with patch.object(provider, "get_client", return_value=fake_client):
            sha = await provider.load_script("return 1")

        assert sha == "sha1"
        fake_client.script_load.assert_awaited_once_with("return 1")

    @pytest.mark.asyncio
    async def test_returns_a_str_sha_unchanged(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        fake_client = MagicMock()
        fake_client.script_load = AsyncMock(return_value="sha1")
        with patch.object(provider, "get_client", return_value=fake_client):
            sha = await provider.load_script("return 1")
        assert sha == "sha1"


class TestPublish:
    """redis-py 5.x's async `RedisCluster` had no `publish()` (6+ added one,
    and the pinned version no longer needs the workaround, but it still works
    on both), and `PUBLISH` is keyless, so `execute_command` has no slot to route
    by unless told a target. Both facts are what made
    `RedisDistributedKeyValueStore.publish_cache_invalidation` fail with
    `'RedisCluster' object has no attribute 'publish'` against MemoryDB."""

    @pytest.mark.asyncio
    async def test_sends_publish_via_execute_command_pinned_to_the_default_node(self):
        from redis.asyncio.cluster import RedisCluster

        # No `mock_cluster_cls` here: patching the class would also replace
        # the `DEFAULT_NODE` constant the provider passes as `target_nodes`.
        provider = ClusterRedisProvider(_config())
        fake_client = MagicMock(spec=RedisCluster)
        fake_client.execute_command = AsyncMock(return_value=2)
        with patch.object(provider, "get_client", return_value=fake_client):
            receivers = await provider.publish("chan", "payload")

        assert receivers == 2
        fake_client.execute_command.assert_awaited_once_with(
            "PUBLISH", "chan", "payload", target_nodes=RedisCluster.DEFAULT_NODE
        )


class TestRespProtocol:
    """redis-py 6+ defaults to RESP3, which returns FT.SEARCH / FT.INFO /
    XREAD replies as maps. The vector store and streams code parse the RESP2
    arrays, so every client the providers build must ask for protocol 2."""

    def test_the_cluster_client_asks_for_resp2(self, mock_cluster_cls: MagicMock) -> None:
        ClusterRedisProvider(_config()).create_client()
        assert mock_cluster_cls.call_args.kwargs["protocol"] == 2

    def test_the_pubsub_client_asks_for_resp2(self) -> None:
        provider = ClusterRedisProvider(_config())
        client = provider.create_pubsub_client()
        assert client.connection_pool.connection_kwargs["protocol"] == 2


class TestKeySlot:
    def test_matches_redis_crc16_slot(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        # CRC16 slot for a fixed key is deterministic; just assert it is a
        # valid Redis Cluster slot rather than pinning the exact value to
        # redis-py's internal implementation.
        slot = provider.key_slot("some-key")
        assert 0 <= slot < 16384

    def test_same_hashtag_maps_to_same_slot(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        assert provider.key_slot("{tenant-a}:foo") == provider.key_slot("{tenant-a}:bar")


class TestConnectionUrl:
    def test_raises_not_implemented(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        with pytest.raises(NotImplementedError):
            provider.connection_url()


class TestPing:
    @pytest.mark.asyncio
    async def test_false_on_exception(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        fake_client = MagicMock()
        fake_client.ping = AsyncMock(side_effect=ConnectionError("down"))
        with patch.object(provider, "get_client", return_value=fake_client):
            assert await provider.ping() is False


class TestClose:
    @pytest.mark.asyncio
    async def test_closes_every_created_client(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        c1 = provider.create_client()
        c2 = provider.create_client()

        await provider.close()

        c1.aclose.assert_awaited_once()
        c2.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dropped_clients_are_not_kept(self, mock_cluster_cls: MagicMock) -> None:
        """A caller that drops its own client must not leave it held by the provider for the life of the process."""
        provider = ClusterRedisProvider(_config())
        for _ in range(200):
            provider.create_client()
            provider.create_pubsub_client()
        gc.collect()

        # Only the provider's own per-thread client (the pub/sub endpoint lookup made it) is still held.
        assert len(provider._created_clients) == len(provider._clients) == 1
        assert len(provider._pubsub_clients) == 0


class TestModeAndCluster:
    def test_is_cluster_true(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        assert provider.is_cluster is True

    def test_mode_is_cluster(self, mock_cluster_cls):
        provider = ClusterRedisProvider(_config())
        assert provider.mode == "cluster"


class TestClientsLoadTheTopologyFirst:
    async def test_a_command_waits_for_the_topology_before_it_is_routed(self, monkeypatch) -> None:
        """redis-py routes a command before it initializes; on a cold client concurrent first commands were sent
        unkeyed, and the reload after their MOVED closed connections in use (a won SET NX was re-sent and lost)."""
        from redis.asyncio.cluster import RedisCluster

        from app.services.redis import cluster_provider

        order: list[str] = []

        async def initialize(self, *args, **kwargs) -> object:
            order.append("initialize")
            return self

        async def execute_command(self, *args, **kwargs) -> bool:
            order.append(f"route {args[0]}")
            return True

        monkeypatch.setattr(RedisCluster, "initialize", initialize)
        monkeypatch.setattr(RedisCluster, "execute_command", execute_command)
        client = ClusterRedisProvider(_config(cluster_endpoints=["n1:7000"])).create_client()

        assert isinstance(client, cluster_provider._InitializedCluster)
        assert await client.execute_command("SET", "k", "v", nx=True) is True
        assert order == ["initialize", "route SET"]
