"""Unit tests for app.health.health.Health class."""

import asyncio
import logging
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from arango.exceptions import ServerVersionError

from app.health.health import (
    Health,
    _startup_max_seconds,
    arango_server_version,
)
from tests.support.log_capture import logged_line


class _Clock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


@contextmanager
def _startup_wait(max_seconds: str) -> Iterator[_Clock]:
    """Run the connector start-up wait on a fake clock, with STARTUP_MAX_SECONDS set to ``max_seconds``. The stall limit
    below it is one second, so that a short limit is one the monitor accepts."""
    clock = _Clock()
    with (
        patch.dict(os.environ, {"STARTUP_MAX_SECONDS": max_seconds, "STARTUP_STALL_SECONDS": "1", "STARTUP_POLL_SECONDS": "1"}),
        patch("app.health.health.monotonic", lambda: clock.now),
        patch("app.health.health.asyncio.sleep", clock.sleep),
    ):
        yield clock


def _make_container(config_overrides=None):
    """Build a mock container with logger and config_service."""
    container = MagicMock()
    container.logger.return_value = MagicMock()
    mock_config_service = MagicMock()
    mock_config_service.get_config = AsyncMock(return_value=config_overrides or {})
    container.config_service.return_value = mock_config_service
    return container


class _SmallRetry(Enum):
    """Override HealthCheckConfig with small retry counts for testing."""
    CONNECTOR_HEALTH_CHECK_MAX_RETRIES = 2
    CONNECTOR_HEALTH_CHECK_RETRY_INTERVAL_SECONDS = 0


class _OneRetry(Enum):
    """Single retry for quick failure tests."""
    CONNECTOR_HEALTH_CHECK_MAX_RETRIES = 1
    CONNECTOR_HEALTH_CHECK_RETRY_INTERVAL_SECONDS = 0


def _mock_aiohttp_session(response_status=200, response_text="OK"):
    """Create a properly-mocked aiohttp session for use with async context managers."""
    mock_response = MagicMock()
    mock_response.status = response_status
    mock_response.text = AsyncMock(return_value=response_text)

    # response context manager (async with session.get(...) as response)
    mock_response_cm = MagicMock()
    mock_response_cm.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response_cm.__aexit__ = AsyncMock(return_value=False)

    # session mock
    mock_session = MagicMock()
    mock_session.get = MagicMock(return_value=mock_response_cm)

    # session context manager (async with aiohttp.ClientSession() as session)
    mock_session_cm = MagicMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_cm.__aexit__ = AsyncMock(return_value=False)

    return mock_session_cm


# ---------------------------------------------------------------------------
# system_health_check
# ---------------------------------------------------------------------------
class TestSystemHealthCheck:
    """Tests for Health.system_health_check()."""

    @pytest.mark.asyncio
    async def test_dispatches_all_sub_checks(self):
        container = _make_container()
        with (
            patch.object(Health, "health_check_kv_store", new_callable=AsyncMock) as kv,
            patch.object(Health, "health_check_arango", new_callable=AsyncMock) as arango,
            patch.object(Health, "health_check_kafka", new_callable=AsyncMock) as kafka,
            patch.object(Health, "health_check_redis", new_callable=AsyncMock) as redis_hc,
            patch.object(Health, "health_check_vector_db", new_callable=AsyncMock) as vdb,
        ):
            await Health.system_health_check(container)
            kv.assert_awaited_once_with(container)
            arango.assert_awaited_once_with(container)
            kafka.assert_awaited_once_with(container)
            redis_hc.assert_awaited_once_with(container)
            vdb.assert_awaited_once_with(container)


# ---------------------------------------------------------------------------
# health_check_connector_service
# ---------------------------------------------------------------------------
class TestHealthCheckConnectorService:
    """Tests for Health.health_check_connector_service()."""

    @pytest.mark.asyncio
    async def test_success_on_first_attempt(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"connectors": {"endpoint": "http://conn:8088"}}
        )

        mock_session_cm = _mock_aiohttp_session(response_status=200)

        with patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm):
            await Health.health_check_connector_service(container)

    @pytest.mark.asyncio
    async def test_uses_default_endpoint_when_config_empty(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(return_value=None)

        mock_session_cm = _mock_aiohttp_session(response_status=200)

        with patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm):
            await Health.health_check_connector_service(container)

    @pytest.mark.asyncio
    async def test_follows_the_endpoint_the_node_app_stores_after_the_wait_began(self, caplog: pytest.LogCaptureFixture) -> None:
        """A first start: the Node app stores the endpoints after this wait began. The wait probes the stored address
        from then on, instead of the address it chose before and that nothing listens on."""
        container = _make_container()
        container.logger.return_value = logging.getLogger("test-connector-wait")
        stored = {"connectors": {"endpoint": "http://127.0.0.1:41234"}}
        container.config_service().get_config = AsyncMock(side_effect=[None, {}, stored, stored])
        probed: list[str] = []

        def session(**_kwargs: object) -> MagicMock:
            session_cm = _mock_aiohttp_session()
            inner = session_cm.__aenter__.return_value

            def get(url: str) -> MagicMock:
                probed.append(url)
                if url != "http://127.0.0.1:41234/health":
                    raise aiohttp.ClientConnectionError("connection refused")
                return _mock_aiohttp_session(response_status=200).__aenter__.return_value.get.return_value

            inner.get = MagicMock(side_effect=get)
            return session_cm

        with (
            patch.dict(os.environ, {"CONNECTOR_BACKEND": ""}),
            _startup_wait("60"),
            patch("app.health.health.aiohttp.ClientSession", side_effect=session),
            caplog.at_level(logging.INFO, "test-connector-wait"),
        ):
            await Health.health_check_connector_service(container)

        assert probed == ["http://localhost:8088/health", "http://localhost:8088/health", "http://127.0.0.1:41234/health"]
        logged_line(caplog.records, logging.INFO, "Connector service address changed to http://127.0.0.1:41234/health")

    @pytest.mark.asyncio
    async def test_keeps_the_stored_endpoint_when_a_later_read_of_the_store_fails(self) -> None:
        """``get_config`` answers None when the store cannot be read, as it does when nothing is stored: the wait goes
        on probing the address it read before, not the fallback."""
        container = _make_container()
        stored = {"connectors": {"endpoint": "http://127.0.0.1:41234"}}
        container.config_service().get_config = AsyncMock(side_effect=[stored, None, {}])
        starting, ready = _mock_aiohttp_session(response_status=503), _mock_aiohttp_session(response_status=200)

        with (
            patch.dict(os.environ, {"CONNECTOR_BACKEND": "http://elsewhere:9000"}),
            _startup_wait("60"),
            patch("app.health.health.aiohttp.ClientSession", side_effect=[starting, starting, ready]),
        ):
            await Health.health_check_connector_service(container)

        probed = [c.args[0] for s in (starting, ready) for c in s.__aenter__.return_value.get.call_args_list]
        assert probed == ["http://127.0.0.1:41234/health"] * 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored", "env", "expected"),
        [
            (None, "http://127.0.0.1:41234/", "http://127.0.0.1:41234/health"),
            ({"connectors": {"endpoint": ""}}, "http://127.0.0.1:41234", "http://127.0.0.1:41234/health"),
            ({"connectors": {"endpoint": "http://conn:9000/"}}, "http://127.0.0.1:41234", "http://conn:9000/health"),
            (None, "", "http://localhost:8088/health"),
        ],
        ids=["env-before-node-stores", "blank-stored", "stored-wins", "default"],
    )
    async def test_the_address_before_the_node_app_stores_one(self, stored: object, env: str, expected: str) -> None:
        """Before the Node app stores the endpoints, the address it will store (CONNECTOR_BACKEND) is probed."""
        container = _make_container()
        container.config_service().get_config = AsyncMock(return_value=stored)
        session_cm = _mock_aiohttp_session(response_status=200)

        with (
            patch.dict(os.environ, {"CONNECTOR_BACKEND": env}),
            patch("app.health.health.aiohttp.ClientSession", return_value=session_cm),
        ):
            await Health.health_check_connector_service(container)

        session_cm.__aenter__.return_value.get.assert_called_once_with(expected)

    @pytest.mark.asyncio
    async def test_raises_after_all_retries_fail(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"connectors": {"endpoint": "http://conn:8088"}}
        )

        mock_session_cm = _mock_aiohttp_session(
            response_status=503, response_text="Service Unavailable"
        )

        with (
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            _startup_wait("2"),
        ):
            with pytest.raises(Exception, match="health check failed"):
                await Health.health_check_connector_service(container)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("setting", "ready_after"),
        [("", 600), ("not-a-number", 600), ("300", 200)],
        ids=["unset", "malformed", "set"],
    )
    async def test_waits_for_a_connector_that_starts_slowly(self, setting: str, ready_after: int) -> None:
        """A connector that needs minutes to start, within the monitor's limit, does not end the service."""
        container = _make_container()

        with _startup_wait(setting) as clock:

            def session(**_kwargs: object) -> MagicMock:
                return _mock_aiohttp_session(response_status=200 if clock.now >= ready_after else 503)

            with patch("app.health.health.aiohttp.ClientSession", side_effect=session):
                await Health.health_check_connector_service(container)

        assert clock.now == ready_after

    @pytest.mark.asyncio
    async def test_gives_up_at_the_startup_limit(self) -> None:
        container = _make_container()

        with (
            patch(
                "app.health.health.aiohttp.ClientSession",
                return_value=_mock_aiohttp_session(response_status=503),
            ),
            _startup_wait("300") as clock,
        ):
            with pytest.raises(Exception, match="health check failed with status 503"):
                await Health.health_check_connector_service(container)

        assert 298 <= clock.now <= 300

    @pytest.mark.asyncio
    async def test_gives_up_at_the_startup_limit_while_a_probe_is_unanswered(self) -> None:
        """A connector that accepts the request and never answers does not hold the start-up past the limit."""
        container = _make_container()
        session_cm = _mock_aiohttp_session()
        session = await session_cm.__aenter__()
        session.get.return_value.__aenter__ = AsyncMock(side_effect=asyncio.Event().wait)
        limits = {"STARTUP_MAX_SECONDS": "1", "STARTUP_STALL_SECONDS": "1", "STARTUP_POLL_SECONDS": "1"}

        with patch.dict(os.environ, limits), patch("app.health.health.aiohttp.ClientSession", return_value=session_cm):
            with pytest.raises(Exception, match="no answer in time"):
                await asyncio.wait_for(Health.health_check_connector_service(container), 30)

        assert session.get.call_count == 1

    @pytest.mark.parametrize(("limits", "expected"), [
        ({}, 900),
        ({"STARTUP_MAX_SECONDS": "1200"}, 1200),
        ({"STARTUP_MAX_SECONDS": "120"}, 120),
        ({"STARTUP_MAX_SECONDS": "100"}, 900),
        ({"STARTUP_MAX_SECONDS": "100", "STARTUP_STALL_SECONDS": "60"}, 100),
        ({"STARTUP_MAX_SECONDS": "100", "STARTUP_STALL_SECONDS": "5", "STARTUP_POLL_SECONDS": "10"}, 900),
        ({"STARTUP_MAX_SECONDS": "soon"}, 900),
    ])
    def test_the_limit_is_the_one_the_process_monitor_applies(self, limits: dict[str, str], expected: int) -> None:
        """The monitor's own check, run on the same settings, gives the same number."""
        text = (Path(__file__).resolve().parents[5] / "deployment" / "process_monitor.sh").read_text()
        defaults = re.findall(r"^STARTUP_(?:POLL|STALL|MAX)_SECONDS=.*$", text, re.MULTILINE)
        check = re.search(r"^check_startup_limits\(\) \{$.*?^\}$", text, re.MULTILINE | re.DOTALL)
        assert len(defaults) == 3
        assert check is not None
        script = "\n".join(["log() { :; }", *defaults, check.group(0), "check_startup_limits", 'echo "$STARTUP_MAX_SECONDS"'])
        applied = subprocess.run(
            ["bash", "-c", script], env={"PATH": os.environ["PATH"], **limits}, capture_output=True, text=True, check=True)

        with patch.dict(os.environ, limits):
            for name in ("STARTUP_POLL_SECONDS", "STARTUP_STALL_SECONDS", "STARTUP_MAX_SECONDS"):
                if name not in limits:
                    os.environ.pop(name, None)
            assert _startup_max_seconds() == int(applied.stdout) == expected

    @pytest.mark.asyncio
    async def test_raises_on_connection_error(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"connectors": {"endpoint": "http://conn:8088"}}
        )

        # Simulate aiohttp.ClientError
        mock_session = MagicMock()
        mock_session.get = MagicMock(side_effect=aiohttp.ClientError("connect failed"))
        mock_session_cm = MagicMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            _startup_wait("1"),
        ):
            with pytest.raises(Exception, match="health check"):
                await Health.health_check_connector_service(container)

    @pytest.mark.asyncio
    async def test_connection_error_attempt_is_info_and_exhaustion_is_error(self) -> None:
        """A refused connection is one retried attempt (INFO); only exhaustion is an ERROR."""
        container = _make_container()
        logger = container.logger.return_value
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"connectors": {"endpoint": "http://conn:8088"}}
        )

        mock_session = MagicMock()
        mock_session.get = MagicMock(side_effect=aiohttp.ClientError("connect failed"))
        mock_session_cm = MagicMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=False)

        expected = "Connection error during connector service health check: connect failed"

        with (
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            _startup_wait("2"),
        ):
            with pytest.raises(Exception, match="Connection error during connector service"):
                await Health.health_check_connector_service(container)

        info_messages = [call.args[0] for call in logger.info.call_args_list]
        assert info_messages.count(expected) == 2
        logger.warning.assert_not_called()
        logger.error.assert_called_once_with(expected)

    @pytest.mark.asyncio
    async def test_non_200_answer_keeps_warning(self) -> None:
        """A connector that answers with a non-200 status is still a WARNING per attempt."""
        container = _make_container()
        logger = container.logger.return_value
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"connectors": {"endpoint": "http://conn:8088"}}
        )

        mock_session_cm = _mock_aiohttp_session(
            response_status=503, response_text="Service Unavailable"
        )

        with (
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            _startup_wait("1"),
        ):
            with pytest.raises(Exception, match="health check failed with status 503"):
                await Health.health_check_connector_service(container)

        logger.warning.assert_called_once_with(
            "Connector service health check failed with status 503: Service Unavailable"
        )


# ---------------------------------------------------------------------------
# health_check_kv_store
# ---------------------------------------------------------------------------
class TestHealthCheckKvStore:
    """Tests for Health.health_check_kv_store() dispatcher."""

    @pytest.mark.asyncio
    async def test_dispatches_to_redis_when_type_redis(self):
        container = _make_container()
        with (
            patch.dict(os.environ, {"KV_STORE_TYPE": "redis"}),
            patch.object(Health, "_health_check_redis_kv_store", new_callable=AsyncMock) as redis_kv,
        ):
            await Health.health_check_kv_store(container)
            redis_kv.assert_awaited_once_with(container)

    @pytest.mark.asyncio
    async def test_dispatches_to_etcd_when_type_etcd(self):
        container = _make_container()
        with (
            patch.dict(os.environ, {"KV_STORE_TYPE": "etcd"}),
            patch.object(Health, "health_check_etcd", new_callable=AsyncMock) as etcd,
        ):
            await Health.health_check_kv_store(container)
            etcd.assert_awaited_once_with(container)

    @pytest.mark.asyncio
    async def test_defaults_to_redis_when_env_missing(self):
        container = _make_container()
        env = os.environ.copy()
        env.pop("KV_STORE_TYPE", None)
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(Health, "_health_check_redis_kv_store", new_callable=AsyncMock) as redis_kv,
        ):
            await Health.health_check_kv_store(container)
            redis_kv.assert_awaited_once_with(container)

    @pytest.mark.asyncio
    async def test_case_insensitive_redis(self):
        container = _make_container()
        with (
            patch.dict(os.environ, {"KV_STORE_TYPE": "REDIS"}),
            patch.object(Health, "_health_check_redis_kv_store", new_callable=AsyncMock) as redis_kv,
        ):
            await Health.health_check_kv_store(container)
            redis_kv.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_blank_value_means_redis_as_the_store_itself_reads_it(self):
        container = _make_container()
        with (
            patch.dict(os.environ, {"KV_STORE_TYPE": ""}),
            patch.object(Health, "_health_check_redis_kv_store", new_callable=AsyncMock) as redis_kv,
        ):
            await Health.health_check_kv_store(container)
            redis_kv.assert_awaited_once()


# ---------------------------------------------------------------------------
# _health_check_redis_kv_store
# ---------------------------------------------------------------------------
class TestHealthCheckRedisKvStore:
    """Tests for Health._health_check_redis_kv_store()."""

    @pytest.mark.asyncio
    async def test_success_on_first_attempt(self):
        container = _make_container()
        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(return_value=True)

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.HealthCheckConfig", _SmallRetry),
        ):
            await Health._health_check_redis_kv_store(container)
            mock_provider.get_client.return_value.ping.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_raises_after_retries_exhausted(self):
        container = _make_container()
        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(side_effect=Exception("connection refused"))

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _SmallRetry),
        ):
            with pytest.raises(Exception, match="connection refused"):
                await Health._health_check_redis_kv_store(container)

    @pytest.mark.asyncio
    async def test_retries_ping_up_to_max_attempts(self):
        """The provider is shared (R11), not opened/closed per attempt; the
        retry loop is bounded by HealthCheckConfig, not by the client."""
        container = _make_container()
        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(side_effect=Exception("refused"))

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception):
                await Health._health_check_redis_kv_store(container)
            assert mock_provider.get_client.return_value.ping.await_count == 1


# ---------------------------------------------------------------------------
# health_check_etcd
# ---------------------------------------------------------------------------
class TestHealthCheckEtcd:
    """Tests for Health.health_check_etcd()."""

    @pytest.mark.asyncio
    async def test_raises_when_etcd_url_not_set(self):
        container = _make_container()
        env = os.environ.copy()
        env.pop("ETCD_URL", None)
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(Exception, match="ETCD_URL"):
                await Health.health_check_etcd(container)

    @pytest.mark.asyncio
    async def test_success_on_first_attempt(self):
        container = _make_container()
        mock_session_cm = _mock_aiohttp_session(
            response_status=200, response_text='{"health":"true"}'
        )

        with (
            patch.dict(os.environ, {"ETCD_URL": "http://etcd:2379"}),
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            patch("app.health.health.HealthCheckConfig", _SmallRetry),
        ):
            await Health.health_check_etcd(container)

    @pytest.mark.asyncio
    async def test_raises_after_retries(self):
        container = _make_container()
        mock_session_cm = _mock_aiohttp_session(response_status=503)

        with (
            patch.dict(os.environ, {"ETCD_URL": "http://etcd:2379"}),
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _SmallRetry),
        ):
            with pytest.raises(Exception, match="health check failed"):
                await Health.health_check_etcd(container)


# ---------------------------------------------------------------------------
# health_check_arango
# ---------------------------------------------------------------------------
class TestHealthCheckArango:
    """Tests for Health.health_check_arango()."""

    @pytest.mark.asyncio
    async def test_skips_when_data_store_not_arangodb(self):
        container = _make_container()
        with patch.dict(os.environ, {"DATA_STORE": "neo4j"}):
            await Health.health_check_arango(container)

    @pytest.mark.asyncio
    async def test_success(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"username": "root", "password": "pw"}
        )

        mock_sys_db = MagicMock()
        mock_sys_db.version.return_value = "3.11.0"
        mock_client = MagicMock()
        mock_client.db.return_value = mock_sys_db
        container.arango_client = AsyncMock(return_value=mock_client)

        with patch.dict(os.environ, {"DATA_STORE": "arangodb"}):
            await Health.health_check_arango(container)

        mock_client.db.assert_called_once_with(
            "_system", username="root", password="pw"
        )

    @pytest.mark.asyncio
    async def test_asks_through_the_apps_database(self) -> None:
        container = _make_container()
        container.config_service().get_config = AsyncMock(
            return_value={"username": "pipeshub_app", "password": "pw", "db": "es"}
        )
        mock_client = MagicMock()
        mock_client.db.return_value.version.return_value = "3.12.4"
        container.arango_client = AsyncMock(return_value=mock_client)

        with patch.dict(os.environ, {"DATA_STORE": "arangodb"}):
            await Health.health_check_arango(container)

        mock_client.db.assert_called_once_with("es", username="pipeshub_app", password="pw")

    @pytest.mark.asyncio
    async def test_raises_on_connection_failure(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"username": "root", "password": "pw"}
        )
        container.arango_client = AsyncMock(side_effect=Exception("conn error"))

        with patch.dict(os.environ, {"DATA_STORE": "arangodb"}):
            with pytest.raises(Exception, match="ArangoDB health check failed"):
                await Health.health_check_arango(container)

    @pytest.mark.asyncio
    async def test_defaults_to_arangodb(self):
        """When DATA_STORE env is not set, defaults to arangodb."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"username": "root", "password": "pw"}
        )

        mock_sys_db = MagicMock()
        mock_sys_db.version.return_value = "3.11.0"
        mock_client = MagicMock()
        mock_client.db.return_value = mock_sys_db
        container.arango_client = AsyncMock(return_value=mock_client)

        env = os.environ.copy()
        env.pop("DATA_STORE", None)
        with patch.dict(os.environ, env, clear=True):
            await Health.health_check_arango(container)


class TestArangoServerVersion:
    """The app's own ArangoDB login has no access to _system, so the version is asked through its database."""

    @staticmethod
    def _client(*answers: object) -> MagicMock:
        client = MagicMock()
        client.db.return_value.version.side_effect = list(answers)
        return client

    @staticmethod
    def _error(code: int) -> ServerVersionError:
        return ServerVersionError(MagicMock(status_code=code, error_code=0, error_message="x"), MagicMock())

    def test_its_database(self) -> None:
        client = self._client("3.12.4")
        assert arango_server_version(client, {"username": "u", "password": "p", "db": "es"}) == "3.12.4"
        assert [c.args[0] for c in client.db.call_args_list] == ["es"]

    def test_system_before_the_database_exists(self) -> None:
        client = self._client(self._error(404), "3.12.4")
        assert arango_server_version(client, {"username": "root", "password": "p", "db": "es"}) == "3.12.4"
        assert [c.args[0] for c in client.db.call_args_list] == ["es", "_system"]

    @pytest.mark.parametrize("code", [401, 503])
    def test_a_refusal_is_not_retried_on_system(self, code: int) -> None:
        client = self._client(self._error(code))
        with pytest.raises(ServerVersionError):
            arango_server_version(client, {"username": "u", "password": "p", "db": "es"})
        assert [c.args[0] for c in client.db.call_args_list] == ["es"]


# ---------------------------------------------------------------------------
# health_check_kafka
# ---------------------------------------------------------------------------
class TestHealthCheckKafka:
    """Tests for Health.health_check_kafka()."""

    @pytest.mark.asyncio
    async def test_success_basic(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"brokers": ["broker1:9092"]}
        )

        mock_consumer = AsyncMock()
        mock_cluster = MagicMock()
        mock_cluster.topics.return_value = ["topic1"]
        mock_consumer._client = MagicMock()
        mock_consumer._client.cluster = mock_cluster
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock()

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer),
        ):
            await Health.health_check_kafka(container)

        mock_consumer.start.assert_awaited_once()
        mock_consumer.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_ssl_sasl_config(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={
                "brokers": ["broker1:9092"],
                "ssl": True,
                "sasl": {"username": "user", "password": "pw", "mechanism": "SCRAM-SHA-512"},
            }
        )

        mock_consumer = AsyncMock()
        mock_consumer._client = MagicMock()
        mock_consumer._client.cluster.topics.return_value = []
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock()

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer) as mock_cls,
        ):
            await Health.health_check_kafka(container)

        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["security_protocol"] == "SASL_SSL"
        assert call_kwargs["sasl_mechanism"] == "SCRAM-SHA-512"
        assert call_kwargs["sasl_plain_username"] == "user"
        assert call_kwargs["sasl_plain_password"] == "pw"

    @pytest.mark.asyncio
    async def test_ssl_without_sasl(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={
                "brokers": ["broker1:9092"],
                "ssl": True,
                "sasl": {},
            }
        )

        mock_consumer = AsyncMock()
        mock_consumer._client = MagicMock()
        mock_consumer._client.cluster.topics.return_value = []
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock()

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer) as mock_cls,
        ):
            await Health.health_check_kafka(container)

        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["security_protocol"] == "SSL"

    @pytest.mark.asyncio
    async def test_no_ssl_config(self):
        """When ssl is not set, no ssl/sasl configs should be added."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"brokers": ["broker1:9092"]}
        )

        mock_consumer = AsyncMock()
        mock_consumer._client = MagicMock()
        mock_consumer._client.cluster.topics.return_value = []
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock()

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer) as mock_cls,
        ):
            await Health.health_check_kafka(container)

        call_kwargs = mock_cls.call_args.kwargs
        assert "security_protocol" not in call_kwargs

    @pytest.mark.asyncio
    async def test_raises_on_connection_error(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"brokers": ["broker1:9092"]}
        )

        mock_consumer = AsyncMock()
        mock_consumer.start = AsyncMock(side_effect=Exception("no broker"))
        mock_consumer.stop = AsyncMock()

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer),
        ):
            with pytest.raises(Exception, match="no broker"):
                await Health.health_check_kafka(container)

    @pytest.mark.asyncio
    async def test_metadata_failure_still_passes(self):
        """If cluster metadata fails but connection works, the check still passes."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"brokers": ["broker1:9092"]}
        )

        mock_consumer = AsyncMock()
        mock_consumer._client = MagicMock()
        mock_consumer._client.cluster.topics.side_effect = Exception("metadata error")
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock()

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer),
        ):
            await Health.health_check_kafka(container)

    @pytest.mark.asyncio
    async def test_consumer_cleanup_on_success(self):
        """Consumer should be stopped even on success."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"brokers": ["broker1:9092"]}
        )

        mock_consumer = AsyncMock()
        mock_consumer._client = MagicMock()
        mock_consumer._client.cluster.topics.return_value = []
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock()

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer),
        ):
            await Health.health_check_kafka(container)

        mock_consumer.stop.assert_awaited_once()


# ---------------------------------------------------------------------------
# health_check_redis
# ---------------------------------------------------------------------------
class TestHealthCheckRedis:
    """Tests for Health.health_check_redis()."""

    @staticmethod
    def _redis_config():
        from app.services.messaging.config import RedisConfig

        return RedisConfig(host="localhost", port=6379, password=None, db=0)

    @pytest.mark.asyncio
    async def test_success(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_redis_config = AsyncMock(return_value=self._redis_config())

        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(return_value=True)

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.HealthCheckConfig", _SmallRetry),
        ):
            await Health.health_check_redis(container)
            mock_provider.get_client.return_value.ping.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_raises_after_retries(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_redis_config = AsyncMock(return_value=self._redis_config())

        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(side_effect=Exception("refused"))

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _SmallRetry),
        ):
            with pytest.raises(Exception, match="refused"):
                await Health.health_check_redis(container)

    @pytest.mark.asyncio
    async def test_retries_ping_up_to_max_attempts(self):
        """The provider is shared (R11), not opened/closed per attempt."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_redis_config = AsyncMock(return_value=self._redis_config())

        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(side_effect=Exception("refused"))

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception):
                await Health.health_check_redis(container)
            assert mock_provider.get_client.return_value.ping.await_count == 1

    @pytest.mark.asyncio
    async def test_redis_error_type(self):
        """RedisError should be caught and retried."""
        from redis.exceptions import RedisError

        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_redis_config = AsyncMock(return_value=self._redis_config())

        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(side_effect=RedisError("redis error"))

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception, match="Failed to connect to Redis"):
                await Health.health_check_redis(container)


# ---------------------------------------------------------------------------
# health_check_vector_db
# ---------------------------------------------------------------------------
class TestHealthCheckVectorDb:
    """Tests for Health.health_check_vector_db()."""

    @pytest.mark.asyncio
    async def test_skips_when_no_vector_db_service(self):
        container = _make_container()
        del container.vector_db_service
        await Health.health_check_vector_db(container)

    @pytest.mark.asyncio
    async def test_success(self):
        from app.services.vector_db.models import HealthStatus
        container = _make_container()
        mock_vdb = AsyncMock()
        mock_vdb.get_service_name = MagicMock(return_value="qdrant")
        health_result = MagicMock()
        health_result.status = HealthStatus.HEALTHY
        health_result.server_version = "1.0"
        health_result.latency_ms = 5
        health_result.message = "ok"
        mock_vdb.health_check = AsyncMock(return_value=health_result)
        container.vector_db_service = AsyncMock(return_value=mock_vdb)

        await Health.health_check_vector_db(container)
        mock_vdb.health_check.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_raises_on_vdb_failure(self):
        from app.services.vector_db.models import HealthStatus
        container = _make_container()
        mock_vdb = AsyncMock()
        mock_vdb.get_service_name = MagicMock(return_value="qdrant")
        health_result = MagicMock()
        health_result.status = HealthStatus.UNHEALTHY
        health_result.message = "vdb down"
        mock_vdb.health_check = AsyncMock(return_value=health_result)
        container.vector_db_service = AsyncMock(return_value=mock_vdb)

        with pytest.raises(Exception, match="vdb down"):
            await Health.health_check_vector_db(container)

    @pytest.mark.asyncio
    async def test_raises_on_service_init_failure(self):
        """If vector_db_service() itself fails, the error propagates."""
        container = _make_container()
        container.vector_db_service = AsyncMock(side_effect=Exception("init failed"))

        with pytest.raises(Exception, match="init failed"):
            await Health.health_check_vector_db(container)


# ---------------------------------------------------------------------------
# Additional tests to cover missing branches and statements
# ---------------------------------------------------------------------------


class TestHealthCheckConnectorServiceAdditional:
    """Additional tests for partial branches in health_check_connector_service."""

    @pytest.mark.asyncio
    async def test_generic_exception_during_request(self):
        """Generic (non-aiohttp) exception is caught and retried (lines 81-83)."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"connectors": {"endpoint": "http://conn:8088"}}
        )

        # session.get raises a generic Exception (not aiohttp.ClientError)
        mock_session = MagicMock()
        mock_session.get = MagicMock(side_effect=RuntimeError("unexpected failure"))
        mock_session_cm = MagicMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            _startup_wait("1"),
        ):
            with pytest.raises(Exception, match="unexpected failure"):
                await Health.health_check_connector_service(container)

    @pytest.mark.asyncio
    async def test_retries_on_non_200_then_succeeds(self):
        """First attempt returns non-200, second attempt succeeds (partial branch 86)."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"connectors": {"endpoint": "http://conn:8088"}}
        )

        # First call: 503, second call: 200
        call_count = 0

        def make_session_cm():
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                return _mock_aiohttp_session(response_status=503, response_text="Unavailable")
            return _mock_aiohttp_session(response_status=200)

        with (
            patch("app.health.health.aiohttp.ClientSession", side_effect=lambda: make_session_cm()),
            _startup_wait("2"),
        ):
            await Health.health_check_connector_service(container)


class TestHealthCheckRedisKvStoreAdditional:
    """Additional tests to cover missing branches in _health_check_redis_kv_store."""

    @pytest.mark.asyncio
    async def test_redis_error_caught(self):
        """RedisError is caught and retried (lines 152-154)."""
        from redis.exceptions import RedisError

        container = _make_container()
        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(side_effect=RedisError("connection lost"))

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception, match="Failed to connect to Redis KV store"):
                await Health._health_check_redis_kv_store(container)

    @pytest.mark.asyncio
    async def test_falsy_ping_is_treated_as_a_failure(self):
        """``ping()`` returning ``False`` (not raising) must still fail the
        check, not be silently treated as healthy."""
        container = _make_container()
        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(return_value=False)

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception, match="Failed to connect to Redis KV store"):
                await Health._health_check_redis_kv_store(container)

    @pytest.mark.asyncio
    async def test_provider_construction_failure_is_retried_not_fatal(self):
        """``get_redis_provider`` raising (e.g. a rejected cluster+db combo)
        must be caught by the same retry loop as a ping failure."""
        container = _make_container()

        with (
            patch(
                "app.health.health.get_redis_provider",
                side_effect=Exception("constructor fail"),
            ),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception, match="constructor fail"):
                await Health._health_check_redis_kv_store(container)


class TestHealthCheckEtcdAdditional:
    """Additional tests for etcd health check missing branches (lines 214-219)."""

    @pytest.mark.asyncio
    async def test_aiohttp_client_error(self):
        """aiohttp.ClientError during etcd health check (lines 214-216)."""
        container = _make_container()

        mock_session = MagicMock()
        mock_session.get = MagicMock(side_effect=aiohttp.ClientError("connect refused"))
        mock_session_cm = MagicMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.dict(os.environ, {"ETCD_URL": "http://etcd:2379"}),
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception, match="Connection error during etcd"):
                await Health.health_check_etcd(container)

    @pytest.mark.asyncio
    async def test_generic_exception(self):
        """Generic exception during etcd health check (lines 217-219)."""
        container = _make_container()

        mock_session = MagicMock()
        mock_session.get = MagicMock(side_effect=RuntimeError("timeout"))
        mock_session_cm = MagicMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.dict(os.environ, {"ETCD_URL": "http://etcd:2379"}),
            patch("app.health.health.aiohttp.ClientSession", return_value=mock_session_cm),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception, match="etcd health check failed.*timeout"):
                await Health.health_check_etcd(container)


class TestHealthCheckKafkaAdditional:
    """Additional tests for kafka health check missing branches (lines 336-337)."""

    @pytest.mark.asyncio
    async def test_consumer_stop_exception_suppressed(self):
        """Exception stopping consumer in finally is logged but not raised (lines 336-337)."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"brokers": ["broker1:9092"]}
        )

        mock_consumer = AsyncMock()
        mock_consumer._client = MagicMock()
        mock_consumer._client.cluster.topics.return_value = []
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock(side_effect=RuntimeError("stop failed"))

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer),
        ):
            # Should not raise despite stop failure
            await Health.health_check_kafka(container)

    @pytest.mark.asyncio
    async def test_consumer_none_when_start_fails(self):
        """When consumer start raises, consumer is still in scope for finally (line 332->exit)."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_config = AsyncMock(
            return_value={"brokers": ["broker1:9092"]}
        )

        # Make AIOKafkaConsumer constructor succeed but start fail
        mock_consumer = AsyncMock()
        mock_consumer.start = AsyncMock(side_effect=Exception("start fail"))
        mock_consumer.stop = AsyncMock()

        with (
            patch.dict(os.environ, {"MESSAGE_BROKER": "kafka"}),
            patch("aiokafka.AIOKafkaConsumer", return_value=mock_consumer),
        ):
            with pytest.raises(Exception, match="start fail"):
                await Health.health_check_kafka(container)
        # Consumer.stop should have been called in finally
        mock_consumer.stop.assert_awaited()


class TestHealthCheckRedisAdditional:
    """Additional tests for redis health check missing branches."""

    @staticmethod
    def _redis_config():
        from app.services.messaging.config import RedisConfig

        return RedisConfig(host="localhost", port=6379, password=None, db=0)

    @pytest.mark.asyncio
    async def test_falsy_ping_is_treated_as_a_failure(self):
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_redis_config = AsyncMock(return_value=self._redis_config())

        mock_provider = MagicMock()
        mock_provider.get_client.return_value.ping = AsyncMock(return_value=False)

        with (
            patch("app.health.health.get_redis_provider", return_value=mock_provider),
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception, match="Failed to connect to Redis"):
                await Health.health_check_redis(container)

    @pytest.mark.asyncio
    async def test_get_redis_config_failure_is_retried_not_fatal(self):
        """A config-service failure (e.g. transient KV outage) must be
        caught by the same retry loop as a ping failure, not propagate
        immediately."""
        container = _make_container()
        mock_config_service = container.config_service()
        mock_config_service.get_redis_config = AsyncMock(
            side_effect=Exception("config unavailable")
        )

        with (
            patch("app.health.health.asyncio.sleep", new_callable=AsyncMock),
            patch("app.health.health.HealthCheckConfig", _OneRetry),
        ):
            with pytest.raises(Exception, match="config unavailable"):
                await Health.health_check_redis(container)
