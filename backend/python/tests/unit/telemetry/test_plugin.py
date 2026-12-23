"""The telemetry plug-in's ``register``: what it attaches to a service."""

import asyncio
import logging
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI

from app import platform_events, plugins
from app.plugins.telemetry import USAGE_PUSH, UsageCollection, listeners, plugin
from app.plugins.telemetry.collection_setting import CollectionSettingWatcher
from app.plugins.telemetry.middleware import MetricsMiddleware


@pytest.fixture
def host(monkeypatch) -> Iterator[plugins.PluginHost]:
    # An entry module another test imported loads the whole manifest, push plug-in included, and keeps it loaded.
    monkeypatch.delitem(plugins._capabilities, USAGE_PUSH, raising=False)
    loaded = plugins.load_plugins("indexing_service", ["app.plugins.telemetry"])
    yield loaded
    loaded.close()


def test_the_plugin_satisfies_the_protocol_and_loads_from_the_manifest_path(host) -> None:
    assert isinstance(plugin, plugins.Plugin)
    assert host.loaded == ["telemetry"] and host.failures == []


def test_install_registers_the_metrics_middleware_for_the_service(host) -> None:
    app = FastAPI()
    host.install(app)
    [middleware] = [m for m in app.user_middleware if m.cls is MetricsMiddleware]
    assert middleware.kwargs == {"service_name": "indexing_service"}


def test_it_provides_the_usage_collection_capability_until_closed() -> None:
    before = plugins.get_capability(plugins.USAGE_COLLECTION)
    loaded = plugins.load_plugins("query_service", ["app.plugins.telemetry"])
    capability = plugins.get_capability(plugins.USAGE_COLLECTION)
    assert isinstance(capability, UsageCollection) and capability.enabled is True
    assert "installed and on" in capability.describe()
    loaded.close()
    assert plugins.get_capability(plugins.USAGE_COLLECTION) in (None, before)


def test_every_handler_listens_exactly_once_however_many_services_load_the_plugin(host) -> None:
    second = plugins.load_plugins("query_service", ["app.plugins.telemetry"])
    try:
        for name, handler in listeners.handlers().items():
            assert sum(1 for h in platform_events._listeners.get(name, ()) if h is handler) == 1, name
    finally:
        second.close()


async def test_alone_it_starts_a_setting_watcher_bound_to_the_service_and_stop_stops_it(host, monkeypatch) -> None:
    started, stopped = [], []

    async def start(self) -> None:
        started.append((self._service_name, self._config_service))

    async def stop(self) -> None:
        stopped.append(self._service_name)

    monkeypatch.setattr(CollectionSettingWatcher, "start", start)
    monkeypatch.setattr(CollectionSettingWatcher, "stop", stop)
    config_service = MagicMock()
    await host.start(config_service=config_service, logger=logging.getLogger("test"))
    assert started == [("indexing_service", config_service)]
    await host.stop()
    await host.stop()
    assert stopped == ["indexing_service"]


async def test_a_watcher_that_cannot_start_is_reported_and_does_not_stop_the_service(host, monkeypatch) -> None:
    async def start(self) -> None:
        raise RuntimeError("no config store")

    monkeypatch.setattr(CollectionSettingWatcher, "start", start)
    await host.start(config_service=MagicMock(), logger=logging.getLogger("test"))
    assert [(f.plugin, f.stage) for f in host.failures] == [("telemetry", "start")]


def test_switched_off_it_adds_no_middleware_and_no_listener(monkeypatch) -> None:
    monkeypatch.setenv("TELEMETRY_COLLECTION_FLAG", "false")
    calls = []
    monkeypatch.setattr(listeners, "subscribe", lambda on: calls.append(on))
    loaded = plugins.load_plugins("query_service", ["app.plugins.telemetry"])
    try:
        app = FastAPI()
        loaded.install(app)
        assert not [m for m in app.user_middleware if m.cls is MetricsMiddleware]
        assert calls == []
        capability = plugins.get_capability(plugins.USAGE_COLLECTION)
        assert capability.enabled is False and "nothing is collected" in capability.describe()
    finally:
        loaded.close()


def test_the_ops_exporter_runs_from_governor_start_to_governor_stop(monkeypatch) -> None:
    from app.plugins.telemetry import ops_exporter

    events = []

    class Exporter:
        def start(self) -> None:
            events.append("start")

        def stop(self) -> None:
            events.append("stop")

    seen = []
    monkeypatch.setattr(ops_exporter, "exporter_from_env", lambda governor, service: seen.append((governor, service)) or Exporter())
    loaded = plugins.load_plugins("indexing_service", ["app.plugins.telemetry"])
    try:
        app = FastAPI()
        loaded.install(app)
        platform_events.emit("resource_governor.started", service="indexing")
        assert events == []  # no governor on the app yet: nothing to export
        app.state.governor = governor = object()
        platform_events.emit("resource_governor.started", service="indexing")
        platform_events.emit("resource_governor.started", service="indexing")
        assert seen == [(governor, "indexing")] and events == ["start"]
        # The record status counts are listened to only while the exporter runs, and land in it.
        assert platform_events.has_listeners("records.indexing_status.counted")
        platform_events.emit("records.indexing_status.counted", records_by_status={"COMPLETED": 3}, fresh_until=float("inf"))
        assert ops_exporter.record_status_metrics()["pipeshub_records_by_indexing_status"] == [[["COMPLETED"], 3.0]]
        platform_events.emit("records.indexing_status.counted", records_by_status=None, fresh_until=None)
        assert ops_exporter.record_status_metrics() == {}
        asyncio.run(loaded.stop())  # the watcher stops first; the exporter serves until the governor has stopped
        assert events == ["start"]
        platform_events.emit("resource_governor.stopped", service="indexing")
        platform_events.emit("resource_governor.stopped", service="indexing")
        assert events == ["start", "stop"]
    finally:
        loaded.close()


def test_the_ops_exporter_stays_off_unless_its_own_switch_is_on(monkeypatch) -> None:
    monkeypatch.delenv("PIPESHUB_METRICS_ENABLED", raising=False)
    loaded = plugins.load_plugins("indexing_service", ["app.plugins.telemetry"])
    try:
        app = FastAPI()
        loaded.install(app)
        app.state.governor = object()
        platform_events.emit("resource_governor.started", service="indexing")
        assert not platform_events.has_listeners("records.indexing_status.counted")  # so the service counts nothing
        platform_events.emit("resource_governor.stopped", service="indexing")
    finally:
        loaded.close()


def test_it_provides_the_prompt_cache_metrics_port_to_the_agent_loop(host) -> None:
    from app.agents.agent_loop.prompt_cache_metrics import prompt_cache_metrics
    from app.plugins.telemetry.modules import prompt_cache_metrics as module

    assert prompt_cache_metrics() is module


@pytest.mark.parametrize(
    ("service", "binds"), [("query_service", True), ("agent_harness_worker", True), ("indexing_service", False)],
)
async def test_only_the_services_whose_agents_call_models_bind_the_prompt_cache_store(
    monkeypatch, service: str, binds: bool,
) -> None:
    from app.plugins.telemetry.modules import prompt_cache_metrics as module

    calls: list[str] = []

    async def bind(config_service, log) -> None:
        calls.append("bind")

    async def close() -> None:
        calls.append("close")

    async def quiet(self) -> None:
        return None

    monkeypatch.setattr(module, "bind_shared_prefix_store", bind)
    monkeypatch.setattr(module, "close_shared_prefix_store", close)
    monkeypatch.setattr(CollectionSettingWatcher, "start", quiet)
    monkeypatch.setattr(CollectionSettingWatcher, "stop", quiet)
    monkeypatch.delitem(plugins._capabilities, USAGE_PUSH, raising=False)
    loaded = plugins.load_plugins(service, ["app.plugins.telemetry"])
    try:
        await loaded.start(config_service=MagicMock(), logger=logging.getLogger("test"))
        await loaded.stop()
    finally:
        loaded.close()
    assert calls == (["bind", "close"] if binds else [])
