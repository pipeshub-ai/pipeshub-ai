"""The model gateway process starts the run usage port and stops it on every exit, as the worker does: a startup step
that fails, and a shutdown step that raises, still reach ``stop``; and the usage lookups of calls cut while the server
drained finish, and record, before it."""

from __future__ import annotations

from typing import Any

import pytest

import app.harness.assembly.services as services_module
import app.model_gateway_main as gateway_main
import app.modules.indexing.replay_set as replay_set
from app.harness.run_usage import RunUsagePort


class _Port(RunUsagePort):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []

    async def start(self, config_service: Any) -> None:  # noqa: ANN401
        self.events.append("start")

    async def stop(self) -> None:
        self.events.append("stop")


class _Config:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _Services:
    def __init__(self) -> None:
        self.shut = False
        self.config = _Config()

    def config_service(self) -> _Config:
        return self.config

    def logger(self) -> object:
        return object()

    def shutdown_resources(self) -> None:
        self.shut = True


class _Server:
    def __init__(self, *_args: object, **_kwargs: object) -> None:
        pass

    async def start(self, **_kwargs: object) -> int:
        raise OSError("address in use")

    async def stop(self) -> None:
        raise AssertionError("never started")


@pytest.mark.parametrize("fails", ["create_gateway", "bind"])
async def test_a_startup_step_that_fails_still_stops_the_usage_port(monkeypatch: pytest.MonkeyPatch, fails: str) -> None:
    port, services = _Port(), _Services()

    async def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    async def broken_gateway(*_args: object, **_kwargs: object) -> object:
        if fails == "create_gateway":
            raise RuntimeError("no config")
        return object()

    monkeypatch.setattr(services_module, "HarnessServices", lambda: services)
    monkeypatch.setattr(replay_set, "check_main_redis_eviction_policy", nothing)
    monkeypatch.setattr(gateway_main, "preload_in_background", lambda: None)
    monkeypatch.setattr(gateway_main, "run_usage", lambda: port)
    monkeypatch.setattr(gateway_main, "create_gateway", broken_gateway)
    monkeypatch.setattr(gateway_main, "ModelGatewayServer", _Server)
    monkeypatch.setattr(gateway_main, "worker_metrics_exposition", lambda _cs: None)

    with pytest.raises((RuntimeError, OSError)):
        await gateway_main.run_gateway(port=1)
    assert port.events == ["start", "stop"]
    assert services.shut
    assert services.config.closed, "its change listener would outlive the process's shutdown"


async def test_on_stop_the_cut_calls_lookups_record_before_the_usage_port_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    port, services = _Port(), _Services()

    class _Gateway:
        async def reconciled(self) -> None:
            port.events.append("reconciled")

    class _Started(_Server):
        async def start(self, **_kwargs: object) -> int:
            return 1

        async def stop(self) -> None:
            port.events.append("server_stopped")

    class _Plugins:
        async def start(self, **_kwargs: object) -> None:
            raise RuntimeError("plug-in down")  # a startup step after the bind: the shutdown path runs from here

        async def stop(self) -> None:
            pass

    async def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    async def gateway(*_args: object, **_kwargs: object) -> _Gateway:
        return _Gateway()

    monkeypatch.setattr(services_module, "HarnessServices", lambda: services)
    monkeypatch.setattr(replay_set, "check_main_redis_eviction_policy", nothing)
    monkeypatch.setattr(gateway_main, "preload_in_background", lambda: None)
    monkeypatch.setattr(gateway_main, "run_usage", lambda: port)
    monkeypatch.setattr(gateway_main, "create_gateway", gateway)
    monkeypatch.setattr(gateway_main, "ModelGatewayServer", _Started)
    monkeypatch.setattr(gateway_main, "plugin_host", _Plugins())
    monkeypatch.setattr(gateway_main, "worker_metrics_exposition", lambda _cs: None)

    with pytest.raises(RuntimeError):
        await gateway_main.run_gateway(port=1)
    assert port.events == ["start", "server_stopped", "reconciled", "stop"]
