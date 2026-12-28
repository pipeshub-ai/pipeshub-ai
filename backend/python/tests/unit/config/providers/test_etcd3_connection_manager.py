"""Tests for app.config.providers.etcd.etcd3_connection_manager."""

import asyncio
import logging
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import etcd3
import pytest

from app.config.providers.etcd.etcd3_connection_manager import (
    ConnectionConfig,
    ConnectionState,
    Etcd3ConnectionManager,
)
from tests.support.eventually import until


class TestConnectionConfig:
    def test_defaults(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        assert cfg.hosts == ["localhost"]
        assert cfg.port == 2379
        assert cfg.timeout == 5.0
        assert cfg.ca_cert is None
        assert cfg.cert_key is None
        assert cfg.cert_cert is None

    def test_custom_values(self):
        cfg = ConnectionConfig(
            hosts=["host1", "host2"],
            port=2380,
            timeout=10.0,
            ca_cert="/path/ca",
            cert_key="/path/key",
            cert_cert="/path/cert",
        )
        assert cfg.hosts == ["host1", "host2"]
        assert cfg.port == 2380
        assert cfg.timeout == 10.0
        assert cfg.ca_cert == "/path/ca"


class TestConnectionState:
    def test_states(self):
        assert ConnectionState.DISCONNECTED == "disconnected"
        assert ConnectionState.CONNECTING == "connecting"
        assert ConnectionState.CONNECTED == "connected"
        assert ConnectionState.FAILED == "failed"


class TestEtcd3ConnectionManagerInit:
    def test_initial_state(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        assert mgr.state == ConnectionState.DISCONNECTED
        assert mgr.client is None
        assert mgr.config is cfg

    def test_with_ssl(self):
        cfg = ConnectionConfig(
            hosts=["localhost"], ca_cert="/ca", cert_key="/key", cert_cert="/cert"
        )
        mgr = Etcd3ConnectionManager(cfg)
        assert mgr.config.ca_cert == "/ca"


class TestConnect:
    @pytest.mark.asyncio
    async def test_successful_connect(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        mock_client = MagicMock()
        with patch.object(mgr, "_create_client", return_value=mock_client):
            await mgr.connect()
        assert mgr.state == ConnectionState.CONNECTED
        assert mgr.client is mock_client

    @pytest.mark.asyncio
    async def test_connect_failure(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        with patch.object(mgr, "_create_client", side_effect=Exception("connection refused")):
            with pytest.raises(ConnectionError, match="Failed to connect"):
                await mgr.connect()
        assert mgr.state == ConnectionState.FAILED

    @pytest.mark.asyncio
    async def test_skip_if_already_connecting(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        mgr.state = ConnectionState.CONNECTING
        await mgr.connect()
        assert mgr.state == ConnectionState.CONNECTING
        assert mgr.client is None


class TestCreateClient:
    def test_creates_client_without_ssl(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        mock_client = MagicMock()
        mock_client.status.return_value = MagicMock()
        with patch("app.config.providers.etcd.etcd3_connection_manager.etcd3.client", return_value=mock_client):
            result = mgr._create_client()
        assert result is mock_client

    def test_creates_client_with_ssl(self):
        cfg = ConnectionConfig(
            hosts=["localhost"], ca_cert="/ca", cert_key="/key", cert_cert="/cert"
        )
        mgr = Etcd3ConnectionManager(cfg)
        mock_client = MagicMock()
        mock_client.status.return_value = MagicMock()
        with patch("app.config.providers.etcd.etcd3_connection_manager.etcd3.client", return_value=mock_client):
            result = mgr._create_client()
        assert result is mock_client

    def test_create_client_failure(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        with patch(
            "app.config.providers.etcd.etcd3_connection_manager.etcd3.client",
            side_effect=Exception("etcd down"),
        ):
            with pytest.raises(Exception, match="etcd down"):
                mgr._create_client()


class TestReconnect:
    @pytest.mark.asyncio
    async def test_reconnect_success(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        old_client = MagicMock()
        mgr.client = old_client
        mgr.state = ConnectionState.CONNECTED

        new_client = MagicMock()
        with patch.object(mgr, "_create_client", return_value=new_client):
            await mgr.reconnect()

        old_client.close.assert_called_once()
        assert mgr.state == ConnectionState.CONNECTED
        assert mgr.client is new_client

    @pytest.mark.asyncio
    async def test_reconnect_close_error_handled(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        old_client = MagicMock()
        old_client.close.side_effect = Exception("close error")
        mgr.client = old_client
        mgr.state = ConnectionState.CONNECTED

        new_client = MagicMock()
        with patch.object(mgr, "_create_client", return_value=new_client):
            await mgr.reconnect()

        assert mgr.state == ConnectionState.CONNECTED

    @pytest.mark.asyncio
    async def test_reconnect_without_existing_client(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        new_client = MagicMock()
        with patch.object(mgr, "_create_client", return_value=new_client):
            await mgr.reconnect()
        assert mgr.state == ConnectionState.CONNECTED


class TestGetClient:
    @pytest.mark.asyncio
    async def test_returns_connected_client(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        mock_client = MagicMock()
        mock_client.endpoint_in_use.is_failed.return_value = False
        mgr.client = mock_client
        mgr.state = ConnectionState.CONNECTED
        result = await mgr.get_client()
        assert result is mock_client

    @pytest.mark.asyncio
    async def test_connects_if_disconnected(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        mock_client = MagicMock()
        with patch.object(mgr, "_create_client", return_value=mock_client):
            result = await mgr.get_client()
        assert result is mock_client
        assert mgr.state == ConnectionState.CONNECTED

    @pytest.mark.asyncio
    async def test_raises_if_no_client(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        with patch.object(mgr, "connect", new_callable=AsyncMock):
            mgr.client = None
            with pytest.raises(ConnectionError, match="No ETCD client"):
                await mgr.get_client()

    @pytest.mark.asyncio
    async def test_a_failed_connect_is_raised_not_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """The store call that asked for the client fails with this error, and its caller logs it."""
        mgr = Etcd3ConnectionManager(ConnectionConfig(hosts=["localhost"]))
        refused = OSError("connection refused")
        client = MagicMock()
        client.status.side_effect = refused
        with patch("app.config.providers.etcd.etcd3_connection_manager.etcd3.client", return_value=client):
            with pytest.raises(ConnectionError, match="Failed to connect to ETCD: connection refused") as raised:
                await mgr.get_client()
        assert raised.value.__cause__ is refused
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.asyncio
    async def test_no_client_is_raised_not_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        mgr = Etcd3ConnectionManager(ConnectionConfig(hosts=["localhost"]))
        with patch.object(mgr, "connect", new_callable=AsyncMock):
            with pytest.raises(ConnectionError, match="No ETCD client"):
                await mgr.get_client()
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


class TestAServerThatDoesNotAnswer:
    """etcd3 refuses its node for 300 s after one unanswered call, so that another node is tried; the manager has a single one."""

    @staticmethod
    def _manager(timeout: float = 5.0) -> Etcd3ConnectionManager:
        return Etcd3ConnectionManager(ConnectionConfig(hosts=["localhost"], timeout=timeout))

    async def test_a_client_that_refuses_its_node_is_replaced_and_closed_later(self) -> None:
        mgr, old, new = self._manager(timeout=0.2), etcd3.client(), MagicMock()
        closed = threading.Event()
        with patch.object(mgr, "_create_client", side_effect=[old, new]), patch.object(old, "close", side_effect=closed.set):
            assert await mgr.get_client() is old
            old.endpoint_in_use.fail()  # what etcd3 does on a timeout or a lost connection
            with pytest.raises(ValueError, match="failed node"):
                old.get("/k")

            before = time.monotonic()
            assert await mgr.get_client() is new
            assert await asyncio.to_thread(closed.wait, 5)
            assert time.monotonic() - before >= mgr.config.timeout  # a call it was still making may take that long

    async def test_one_failed_attempt_answers_every_call_that_waited_for_it(self) -> None:
        """Tried one after the other, up to ``timeout`` each, the last of them would wait for all."""
        mgr, attempts, release = self._manager(), [], threading.Event()

        def refuse() -> None:
            attempts.append(1)
            assert release.wait(5)
            raise OSError("no answer")

        with patch.object(mgr, "_create_client", side_effect=refuse):
            calls = [asyncio.create_task(mgr.get_client()) for _ in range(5)]
            assert await until(lambda: attempts)
            release.set()
            results = await asyncio.gather(*calls, return_exceptions=True)
            assert [type(r) for r in results] == [ConnectionError] * 5
            assert len(attempts) == 1

            with pytest.raises(ConnectionError):  # a later call makes an attempt of its own
                await mgr.get_client()
            assert len(attempts) == 2

    async def test_a_connect_its_caller_gave_up_on_does_not_stop_the_next_one(self) -> None:
        """Reads of the configuration have a deadline. Cancelled by it, the first connect left every later call without a client."""
        mgr, client, release = self._manager(), MagicMock(), threading.Event()
        with patch.object(mgr, "_create_client", side_effect=lambda: release.wait(5)), pytest.raises(TimeoutError):
            await asyncio.wait_for(mgr.get_client(), 0.05)
        release.set()
        with patch.object(mgr, "_create_client", return_value=client):
            assert await mgr.get_client() is client

    async def test_an_outage_is_announced_once_not_on_every_attempt(self, caplog: pytest.LogCaptureFixture) -> None:
        mgr = self._manager()
        with caplog.at_level(logging.INFO, logger="etcd"), patch.object(mgr, "_create_client", side_effect=OSError("refused")):
            for _ in range(3):
                with pytest.raises(ConnectionError):
                    await mgr.get_client()
        assert len(caplog.records) == 1
        assert "Connecting to ETCD cluster at localhost:2379" in caplog.text


class TestClose:
    @pytest.mark.asyncio
    async def test_close_with_client(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        mock_client = MagicMock()
        mgr.client = mock_client
        mgr.state = ConnectionState.CONNECTED
        await mgr.close()
        mock_client.close.assert_called_once()
        assert mgr.client is None
        assert mgr.state == ConnectionState.DISCONNECTED

    @pytest.mark.asyncio
    async def test_close_without_client(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        await mgr.close()
        assert mgr.client is None
        assert mgr.state == ConnectionState.DISCONNECTED

    @pytest.mark.asyncio
    async def test_close_error_handled(self):
        cfg = ConnectionConfig(hosts=["localhost"])
        mgr = Etcd3ConnectionManager(cfg)
        mock_client = MagicMock()
        mock_client.close.side_effect = Exception("close error")
        mgr.client = mock_client
        mgr.state = ConnectionState.CONNECTED
        await mgr.close()
        assert mgr.client is None
        assert mgr.state == ConnectionState.DISCONNECTED


class TestTwoEventLoops:
    """QA6-F10: ConfigurationService's watch thread runs its own event loop on the manager the service's loop uses."""

    def test_two_loops_connecting_at_once_both_get_the_one_client(self) -> None:
        mgr = Etcd3ConnectionManager(ConnectionConfig(hosts=["localhost"]))
        client, entered, release, created = MagicMock(), threading.Event(), threading.Event(), []
        client.endpoint_in_use.is_failed.return_value = False

        def slow_create() -> MagicMock:
            created.append(1)
            entered.set()
            assert release.wait(10)
            return client

        results: dict[str, object] = {}

        def in_own_loop(name: str) -> None:
            try:
                results[name] = asyncio.run(asyncio.wait_for(mgr.get_client(), 8))
            except BaseException as error:  # the failure is the assertion below
                results[name] = error

        with patch.object(mgr, "_create_client", side_effect=slow_create):
            first = threading.Thread(target=in_own_loop, args=("service",))
            first.start()
            assert entered.wait(10)
            second = threading.Thread(target=in_own_loop, args=("watch",))
            second.start()
            # The second loop is waiting on the connect in progress, not skipping it or failing on the lock.
            second.join(0.3)
            assert second.is_alive()
            release.set()
            first.join(10)
            # Promptly: an asyncio.Lock released from the other loop's thread left this loop asleep.
            second.join(3)
            woken = not second.is_alive()
            second.join(10)
        assert woken, "the waiting loop was not woken when the connect finished"
        assert results == {"service": client, "watch": client}
        assert created == [1]
