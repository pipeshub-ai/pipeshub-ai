"""The push plug-in's ``register``: it runs the pusher in place of the telemetry plug-in's setting watcher."""

import logging
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from app import plugins
from app.plugins.telemetry import USAGE_PUSH
from app.plugins.telemetry.collection_setting import CollectionSettingWatcher
from app.plugins.telemetry_push import plugin
from app.plugins.telemetry_push.pusher import MetricsPusher

BOTH = ["app.plugins.telemetry", "app.plugins.telemetry_push"]


@pytest.fixture
def host() -> Iterator[plugins.PluginHost]:
    loaded = plugins.load_plugins("indexing_service", BOTH)
    yield loaded
    loaded.close()


def _record(monkeypatch, cls: type, started: list, stopped: list) -> None:
    async def start(self) -> None:
        started.append((cls.__name__, self._service_name, self._config_service))

    async def stop(self) -> None:
        stopped.append((cls.__name__, self._service_name))

    monkeypatch.setattr(cls, "start", start)
    monkeypatch.setattr(cls, "stop", stop)


def test_the_plugin_satisfies_the_protocol_and_loads_after_telemetry(host) -> None:
    assert isinstance(plugin, plugins.Plugin)
    assert host.loaded == ["telemetry", "telemetry_push"] and host.failures == []
    assert plugins.get_capability(USAGE_PUSH) is MetricsPusher


async def test_start_runs_the_pusher_and_not_the_watcher_and_stop_stops_it(host, monkeypatch) -> None:
    started, stopped = [], []
    _record(monkeypatch, MetricsPusher, started, stopped)
    _record(monkeypatch, CollectionSettingWatcher, started, stopped)
    config_service = MagicMock()
    await host.start(config_service=config_service, logger=logging.getLogger("test"))
    assert started == [("MetricsPusher", "indexing_service", config_service)]
    await host.stop()
    await host.stop()
    assert stopped == [("MetricsPusher", "indexing_service")]


async def test_a_pusher_that_cannot_start_is_reported_and_does_not_stop_the_service(host, monkeypatch) -> None:
    async def start(self) -> None:
        raise RuntimeError("no config store")

    monkeypatch.setattr(MetricsPusher, "start", start)
    await host.start(config_service=MagicMock(), logger=logging.getLogger("test"))
    assert [(f.plugin, f.stage) for f in host.failures] == [("telemetry_push", "start")]


def test_closing_the_host_withdraws_the_capability() -> None:
    loaded = plugins.load_plugins("query_service", BOTH)
    loaded.close()
    assert plugins.get_capability(USAGE_PUSH) is None
