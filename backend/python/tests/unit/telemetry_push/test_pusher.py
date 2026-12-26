"""Unit tests for app.plugins.telemetry_push.pusher — the metrics push loop."""

import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.edition import DEFAULT_METRICS_PUSH_URL
from app.plugins.telemetry.event_buffer import event_buffer
from app.plugins.telemetry_push.pusher import (
    METRICS_CONFIG_KEY,
    REQUIRED_CONFIG_FIELDS,
    MetricsPusher,
    _as_bool,
    _as_dict,
)
from app.utils import logging_fields
from tests.support.log_capture import assert_text_free

# A Cloudflare 520 page, as the collector's proxy answered on a live install.
PROXY_PAGE = "<!DOCTYPE html><title>collector.example | 520: Web server is returning an unknown error</title>"


@pytest.fixture(autouse=True)
def _fresh_log_once() -> None:
    for key in [k for k in logging_fields._log_once_last if k.startswith("telemetry.pusher:")]:
        del logging_fields._log_once_last[key]


def real_logger(pusher: MetricsPusher) -> logging.Logger:
    pusher._logger = logging.getLogger("tests.telemetry.pusher")
    pusher._logger.setLevel(logging.DEBUG)
    return pusher._logger


def make_pusher(config: dict | None = None) -> MetricsPusher:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value=config or {})
    config_service.set_config = AsyncMock()
    return MetricsPusher(config_service, "query_service", MagicMock())


def node_config(**overrides) -> dict:
    """A config as the Node service persists it (all required fields present)."""
    return {
        "serverUrl": "http://localhost:3031/collect-metrics",
        "installId": "install-1",
        "apiKey": "k",
        "appVersion": "1.0.0",
        "pushIntervalMs": "300000",
        "enableMetricCollection": "true",
        **overrides,
    }


class TestAsDict:
    def test_passes_dict_through(self):
        assert _as_dict({"a": 1}) == {"a": 1}

    def test_parses_json_string(self):
        assert _as_dict('{"a": 1}') == {"a": 1}

    def test_invalid_json_and_non_dict_values_return_empty(self):
        assert _as_dict("not-json") == {}
        assert _as_dict("[1, 2]") == {}
        assert _as_dict(None) == {}
        assert _as_dict("") == {}


class TestAsBool:
    def test_bool_passthrough(self):
        assert _as_bool(True) is True
        assert _as_bool(False) is False

    def test_truthy_strings(self):
        for value in ("1", "true", "TRUE", " yes ", "on"):
            assert _as_bool(value) is True

    def test_falsy_strings(self):
        for value in ("0", "false", "off", "no", "random"):
            assert _as_bool(value) is False

    def test_non_string_non_bool_uses_default(self):
        assert _as_bool(None) is True
        assert _as_bool(42, default=False) is False


class TestHasSamples:
    def test_comments_only_is_false(self):
        pusher = make_pusher()
        assert pusher._has_samples("# HELP x y\n# TYPE x counter\n\n") is False

    def test_sample_line_is_true(self):
        pusher = make_pusher()
        assert pusher._has_samples('# HELP x y\nx{a="b"} 1.0\n') is True


class TestCollectorUrl:
    def test_replaces_collect_metrics_suffix(self):
        url = MetricsPusher._collector_url(
            "https://collector.io/collect-metrics", "collect-events"
        )
        assert url == "https://collector.io/collect-events"

    def test_builds_root_path_when_no_collect_metrics(self):
        url = MetricsPusher._collector_url("https://collector.io/ingest", "collect-events")
        assert url == "https://collector.io/collect-events"


class TestHeaders:
    def test_includes_request_id_and_version(self):
        headers = MetricsPusher._headers({"token": ""})
        assert headers["X-Metrics-Version"] == "2"
        assert headers["x-request-id"].startswith("sys-")
        assert "Authorization" not in headers

    def test_bearer_token_when_configured(self):
        headers = MetricsPusher._headers({"token": "secret"})
        assert headers["Authorization"] == "Bearer secret"


class TestPushUrl:
    def test_edition_default_matches_the_expected_one(self) -> None:
        from tests.support.edition_defaults import DEFAULT_METRICS_PUSH_URL as expected

        assert DEFAULT_METRICS_PUSH_URL == expected

    async def test_stored_url_is_used_only_where_the_edition_has_a_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("METRICS_SERVER_URL", raising=False)
        cfg = await make_pusher(node_config())._load_config()

        assert cfg is not None
        assert cfg["url"] == ("http://localhost:3031/collect-metrics" if DEFAULT_METRICS_PUSH_URL else "")

    async def test_environment_names_the_push_where_the_edition_has_no_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("METRICS_SERVER_URL", "http://localhost:3032/collect-metrics")
        cfg = await make_pusher(node_config())._load_config()

        assert cfg is not None
        assert cfg["url"] == ("http://localhost:3031/collect-metrics" if DEFAULT_METRICS_PUSH_URL else "http://localhost:3032/collect-metrics")

    async def test_config_without_a_stored_url_still_carries_the_consent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("METRICS_SERVER_URL", raising=False)
        stored = node_config(enableMetricCollection="false")
        del stored["serverUrl"]
        cfg = await make_pusher(stored)._load_config()

        assert cfg is not None
        assert cfg["enabled"] is False
        assert cfg["url"] == ""


class TestLoadConfig:
    async def test_reads_node_published_config(self):
        pusher = make_pusher(
            node_config(
                serverUrl="https://collector.io/collect-metrics",
                enableMetricCollection="false",
                installId="install-2",
            )
        )

        cfg = await pusher._load_config()

        assert cfg is not None
        assert cfg["url"] == ("https://collector.io/collect-metrics" if DEFAULT_METRICS_PUSH_URL else "")
        assert cfg["token"] == "k"
        assert cfg["interval_s"] == 300.0
        assert cfg["enabled"] is False
        assert cfg["install_id"] == "install-2"

    async def test_uses_node_published_app_version(self):
        pusher = make_pusher(node_config(appVersion="2.5.0"))

        cfg = await pusher._load_config()

        assert cfg is not None
        assert cfg["version"] == "2.5.0"

    async def test_invalid_push_interval_falls_back_to_default(self):
        for bad in ("not-a-number", "0", "-5000"):
            pusher = make_pusher(node_config(pushIntervalMs=bad))

            cfg = await pusher._load_config()

            assert cfg is not None, f"pushIntervalMs={bad!r}"
            assert cfg["interval_s"] == 300.0, f"pushIntervalMs={bad!r}"

    async def test_none_until_node_publishes_all_required_fields(self):
        for missing in REQUIRED_CONFIG_FIELDS:
            config = node_config()
            del config[missing]
            pusher = make_pusher(config)

            assert await pusher._load_config() is None
            pusher._config_service.set_config.assert_not_called()

    async def test_empty_store_returns_none_and_never_writes(self):
        pusher = make_pusher({})

        assert await pusher._load_config() is None
        pusher._config_service.set_config.assert_not_called()

    async def test_reads_config_from_shared_key(self):
        pusher = make_pusher(node_config())
        await pusher._load_config()

        pusher._config_service.get_config.assert_called_once_with(
            METRICS_CONFIG_KEY, default={}
        )


class TestConfigDeferral:
    async def test_defers_push_until_node_publishes_config(self):
        pusher = make_pusher({"enableMetricCollection": "true"})
        pusher._push = AsyncMock()
        pusher._ship_events = AsyncMock()

        with (
            patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled") as consent_mock,
            patch(
                "asyncio.sleep",
                AsyncMock(side_effect=[None, asyncio.CancelledError]),
            ),
        ):
            try:
                await pusher._run()
            except asyncio.CancelledError:
                pass

        pusher._push.assert_not_called()
        pusher._ship_events.assert_not_called()
        consent_mock.assert_not_called()
        # The "waiting for config" notice is logged once, not every tick.
        pusher._logger.info.assert_called_once()

    async def test_pushes_once_node_publishes_config(self, monkeypatch: pytest.MonkeyPatch):
        # Names the push wherever the edition has no default; where it has one, the stored URL wins.
        monkeypatch.setenv("METRICS_SERVER_URL", "http://localhost:3031/collect-metrics")
        pusher = make_pusher()
        pusher._config_service.get_config = AsyncMock(
            side_effect=[{}, node_config()]
        )
        pusher._push = AsyncMock()
        pusher._ship_events = AsyncMock()

        with (
            patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled"),
            patch(
                "asyncio.sleep",
                AsyncMock(side_effect=[None, asyncio.CancelledError]),
            ),
        ):
            try:
                await pusher._run()
            except asyncio.CancelledError:
                pass

        pusher._push.assert_called_once()
        assert pusher._push.call_args.args[0]["install_id"] == "install-1"


class TestRunLoop:
    async def test_pushes_and_ships_when_enabled(self, monkeypatch: pytest.MonkeyPatch):
        # Names the push wherever the edition has no default; where it has one, the stored URL wins.
        monkeypatch.setenv("METRICS_SERVER_URL", "http://localhost:3031/collect-metrics")
        pusher = make_pusher(node_config())
        pusher._push = AsyncMock()
        pusher._ship_events = AsyncMock()

        with (
            patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled") as consent_mock,
            patch("asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)),
        ):
            try:
                await pusher._run()
            except asyncio.CancelledError:
                pass

        consent_mock.assert_called_once_with("query_service", True)
        pusher._push.assert_called_once()
        pusher._ship_events.assert_called_once()

    async def test_does_not_transmit_when_consent_is_off(self):
        pusher = make_pusher(node_config(enableMetricCollection="false"))
        pusher._push = AsyncMock()
        pusher._ship_events = AsyncMock()

        with (
            patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled") as consent_mock,
            patch("asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)),
        ):
            try:
                await pusher._run()
            except asyncio.CancelledError:
                pass

        consent_mock.assert_called_once_with("query_service", False)
        pusher._push.assert_not_called()
        pusher._ship_events.assert_not_called()

    async def test_config_error_is_swallowed_and_loop_continues(self, caplog):
        pusher = make_pusher()
        real_logger(pusher)
        pusher._config_service.get_config = AsyncMock(side_effect=ConnectionError("boom"))

        with (
            caplog.at_level(logging.DEBUG),
            patch("asyncio.sleep", AsyncMock(side_effect=[None, asyncio.CancelledError])),
        ):
            try:
                await pusher._run()
            except asyncio.CancelledError:
                pass

        lines = [r for r in caplog.records if r.getMessage() == "telemetry.push.failed"]
        # Two failing ticks: the first is a WARNING, the repeat within the hour is DEBUG.
        assert [r.levelno for r in lines] == [logging.WARNING, logging.DEBUG]

    async def test_failed_tick_logs_no_exception_text(self, caplog) -> None:
        secret = "collector-said-sk_live_7f3a9c2e1b"  # shaped to pass the redactor's patterns
        pusher = make_pusher()
        real_logger(pusher)
        for exc in (ConnectionError(secret), RuntimeError(secret)):  # WARNING without a stack; ERROR with one
            pusher._config_service.get_config = AsyncMock(side_effect=exc)
            with (
                patch("asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)),
                contextlib.suppress(asyncio.CancelledError),
            ):
                await pusher._run()

        lines = [r for r in caplog.records if r.getMessage() == "telemetry.push.failed"]
        assert [r.levelno for r in lines] == [logging.WARNING, logging.ERROR]
        assert lines[1].exc_text  # the stack is kept, with its messages omitted
        assert_text_free(caplog.records, secret, "sk_live")


class TestStartStop:
    async def test_start_creates_task_and_stop_cancels_it(self):
        pusher = make_pusher(node_config(enableMetricCollection="false"))

        await pusher.start()
        assert pusher._task is not None
        assert not pusher._task.done()

        await pusher.stop()
        assert pusher._task.done()

    async def test_start_is_idempotent_while_running(self):
        pusher = make_pusher(node_config(enableMetricCollection="false"))

        await pusher.start()
        task = pusher._task
        await pusher.start()

        assert pusher._task is task
        await pusher.stop()


def mock_session_returning(status: int, body: str = "") -> MagicMock:
    """An ``aiohttp.ClientSession`` factory whose POST resolves to *status*."""
    resp = MagicMock(status=status)
    resp.text = AsyncMock(return_value=body)
    post_cm = MagicMock()
    post_cm.__aenter__ = AsyncMock(return_value=resp)
    post_cm.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post = MagicMock(return_value=post_cm)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=session_cm)


class TestPush:
    PUSH_CFG = {
        "url": "http://localhost:3031/collect-metrics",
        "token": "k",
        "install_id": "install-1",
        "version": "1.0.0",
    }

    async def test_resets_registry_when_collector_responds_413(self, caplog):
        pusher = make_pusher()
        real_logger(pusher)

        with (
            patch("app.plugins.telemetry_push.pusher.METRICS_BACKEND") as backend_mock,
            patch("aiohttp.ClientSession", mock_session_returning(413, "too large")),
        ):
            backend_mock.serialize.return_value = 'x{a="b"} 1.0\n'
            await pusher._push(self.PUSH_CFG)

        backend_mock.reset.assert_called_once()
        assert [r.levelno for r in caplog.records] == [logging.WARNING]
        assert_text_free(caplog.records, "too large")

    async def test_local_only_families_never_leave_the_install(self) -> None:
        """The prompt-cache families carry model names and routes: they stay with the install's operators."""
        session = mock_session_returning(200)
        text = (
            "# HELP pipeshub_llm_cache_calls_total t\n# TYPE pipeshub_llm_cache_calls_total counter\n"
            'pipeshub_llm_cache_calls_total{route="main",model="my-azure-deployment",reported="true"} 1.0\n'
            'pipeshub_llm_call_gap_seconds_bucket{route="main",le="300.0"} 1.0\n'
            'pipeshub_http_requests_total{route="/x"} 2.0\n'
        )
        with patch("app.plugins.telemetry_push.pusher.METRICS_BACKEND") as backend_mock, patch("aiohttp.ClientSession", session):
            backend_mock.serialize.return_value = text
            await make_pusher()._push(self.PUSH_CFG)
        sent = session.return_value.__aenter__.return_value.post.call_args.kwargs["json"]["metrics"]
        assert sent == 'pipeshub_http_requests_total{route="/x"} 2.0\n'

    async def test_does_not_reset_registry_on_other_errors(self, caplog):
        pusher = make_pusher()
        real_logger(pusher)

        with (
            patch("app.plugins.telemetry_push.pusher.METRICS_BACKEND") as backend_mock,
            patch("aiohttp.ClientSession", mock_session_returning(500, "boom")),
        ):
            backend_mock.serialize.return_value = 'x{a="b"} 1.0\n'
            await pusher._push(self.PUSH_CFG)

        backend_mock.reset.assert_not_called()
        assert [r.levelno for r in caplog.records] == [logging.WARNING]

    async def test_rejection_line_carries_status_not_body(self, caplog) -> None:
        pusher = make_pusher()
        real_logger(pusher)

        with (
            caplog.at_level(logging.DEBUG),
            patch("app.plugins.telemetry_push.pusher.METRICS_BACKEND") as backend_mock,
            patch("aiohttp.ClientSession", mock_session_returning(520, PROXY_PAGE)),
        ):
            backend_mock.serialize.return_value = 'x{a="b"} 1.0\n'
            await pusher._push(self.PUSH_CFG)
            await pusher._push(self.PUSH_CFG)

        lines = [r for r in caplog.records if r.getMessage() == "telemetry.metrics_push.rejected"]
        assert [r.levelno for r in lines] == [logging.WARNING, logging.DEBUG]
        assert lines[0].status == 520
        assert lines[0].error_class == "upstream_5xx"
        assert_text_free(caplog.records, PROXY_PAGE, "520: Web server", "DOCTYPE")


class TestShipEvents:
    async def test_skips_post_when_buffer_is_empty(self):
        event_buffer.drain()
        pusher = make_pusher()

        with patch("aiohttp.ClientSession") as session_mock:
            await pusher._ship_events(
                {
                    "url": "http://localhost:3031/collect-metrics",
                    "token": "",
                    "install_id": "i",
                }
            )

        session_mock.assert_not_called()

    async def test_rejection_counts_dropped_events_without_body(self, caplog) -> None:
        event_buffer.drain()
        event_buffer.enqueue({"event": "search_performed"})
        event_buffer.enqueue({"event": "agent_run"})
        pusher = make_pusher()
        real_logger(pusher)

        with patch("aiohttp.ClientSession", mock_session_returning(502, PROXY_PAGE)):
            await pusher._ship_events(
                {"url": "http://localhost:3031/collect-metrics", "token": "", "install_id": "i", "version": "1"}
            )

        (line,) = [r for r in caplog.records if r.getMessage() == "telemetry.events_push.rejected"]
        assert line.levelno == logging.WARNING
        assert line.status == 502
        assert line.events_dropped == 2
        assert_text_free(caplog.records, PROXY_PAGE, "DOCTYPE")
