"""``run_worker`` with its outside services stubbed (no Docker, no network), for the tests that drive the worker from
start to a SIGTERM. The engine worker, its assembler and the sandbox clients stay real. Each test sets the claimer
itself (what its runs do, and when the SIGTERM comes), and the driver it passes to ``run_worker``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from app import harness_main
from app.harness.engines import worker as engine_worker_module
from app.harness.engines.worker import EnginePlan
from app.harness.sandbox import client as sandbox_client
from harness_core.sandbox.failover import FailoverSandboxBroker, SandboxProvider
from harness_core.sandbox.provider import BrokerSandboxProvider, SandboxProviderKind
from harness_core.sandbox.remote.client import RemoteSandboxBroker

if TYPE_CHECKING:
    import pytest

BROKER_URL = "http://broker.invalid"
PROCESS_BROKER_URL = "http://process-broker.invalid"
LOGGER = "tests.harness_worker"


class _Auth:
    async def headers(self) -> dict[str, str]:
        return {}


def opened_provider(url: str) -> BrokerSandboxProvider[FailoverSandboxBroker]:
    """A Docker provider over a primary and a fallback broker client, each holding its session as ``open`` leaves it
    (``open`` asks the broker for its modes). Call it inside the test's event loop."""
    brokers = [RemoteSandboxBroker(f"{url}/{name}", _Auth()) for name in ("primary", "fallback")]
    for broker in brokers:
        _ = broker._http()  # pyright: ignore[reportPrivateUsage]
    return BrokerSandboxProvider(
        FailoverSandboxBroker([SandboxProvider(name, b) for name, b in zip(("primary", "fallback"), brokers)]),
        SandboxProviderKind.DOCKER,
    )


class Closable:
    async def aclose(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def start(self, *_: object, **__: object) -> None:
        return None


class StubJournal(Closable):
    """The journal client: no run is claimed through it."""

    def __init__(self, **_: object) -> None:
        pass

    def advertise(self, _capabilities: object) -> None:
        return None

    def attempt_route(self, *_: object) -> Any:  # noqa: ANN401
        raise AssertionError("no run is claimed")


class StubConfigService:
    """Holds no settings; counts how often it was closed."""

    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class StubServices:
    def __init__(self) -> None:
        self.config = StubConfigService()

    def logger(self) -> logging.Logger:
        return logging.getLogger(LOGGER)

    def config_service(self) -> Any:  # noqa: ANN401
        return self.config

    def blob_store(self) -> object:
        return object()

    def graph_provider(self) -> object:
        return object()

    def shutdown_resources(self) -> None:
        return None


class _Consumer(Closable):
    async def start(self, *_: object, **__: object) -> None:
        await asyncio.Event().wait()


async def _none(*_: object, **__: object) -> None:
    return None


def stub_worker(monkeypatch: pytest.MonkeyPatch) -> StubServices:
    """Stubs ``run_worker``'s outside services, with engine runs on: the broker answers at once (``plan_engines``),
    the journal is ``StubJournal`` and every run slot is one. Returns the services container the worker gets."""
    services = StubServices()
    monkeypatch.setenv("HARNESS_TOOL_GATEWAY_URL", "http://worker.invalid/harness/tool-gateway")
    monkeypatch.setenv(engine_worker_module.ENGINE_RUNS_ENV, "true")
    monkeypatch.setattr(harness_main, "validate_env_flags", lambda: None)
    monkeypatch.setattr(harness_main, "mark_process_non_dumpable", lambda: None)
    monkeypatch.setattr(harness_main, "preload_in_background", lambda: None)
    monkeypatch.setattr(harness_main, "HarnessServices", lambda: services)
    monkeypatch.setattr("app.harness.assembly.services.HarnessServices", lambda: services)
    monkeypatch.setattr(harness_main, "configure_envelope", _none)

    async def plan(_services: object) -> EnginePlan:
        return EnginePlan(opened_provider(BROKER_URL), (), 0)

    async def open_provider(_config: object) -> BrokerSandboxProvider[FailoverSandboxBroker]:
        return opened_provider(PROCESS_BROKER_URL)

    monkeypatch.setattr(harness_main, "plan_engines", plan)
    monkeypatch.setattr(sandbox_client, "open_sandbox_provider", open_provider)
    monkeypatch.setattr(sandbox_client.process_broker_client, "_client", None)
    monkeypatch.setattr(sandbox_client.process_broker_client, "_config", None)

    class _LiveBus:
        @staticmethod
        async def create(_config: object) -> None:
            return None

    monkeypatch.setattr(harness_main, "RedisLiveBus", _LiveBus)
    monkeypatch.setattr(harness_main, "ConfiguredWorkerCredential", lambda _config: object())
    monkeypatch.setattr(harness_main, "NodeJournal", StubJournal)
    monkeypatch.setattr(harness_main, "worker_live_layer", lambda *_a, **_k: Closable())
    monkeypatch.setattr(harness_main, "RunPolicies", lambda *_a, **_k: object())

    async def admission(*_: object) -> None:
        return None

    monkeypatch.setattr(harness_main, "provider_admission", admission)

    async def blob_store(self: object) -> object:
        return object()

    monkeypatch.setattr(harness_main.ContainerServices, "blob_store", blob_store)
    monkeypatch.setattr(harness_main, "PipesHubBinaryObjectStore", lambda _store: object())
    monkeypatch.setattr(harness_main, "PipesHubRuntimeAssembler", lambda *_a, **_k: object())
    monkeypatch.setattr(harness_main, "run_slots", lambda: 1)

    async def consumer_config(*_: object, **__: object) -> object:
        return object()

    monkeypatch.setattr(harness_main.MessagingUtils, "create_consumer_config", consumer_config)
    monkeypatch.setattr(harness_main.MessagingFactory, "create_consumer", lambda **_: _Consumer())
    monkeypatch.setattr(harness_main, "RevocationRefresher", lambda *_a, **_k: Closable())
    monkeypatch.setattr(harness_main, "freeze_startup_heap", lambda _log: None)
    monkeypatch.setattr("app.harness.repositories.publish_cache_status", _none)
    monkeypatch.setattr(harness_main, "references_job", lambda *_a: None)
    monkeypatch.setattr(harness_main, "log_capabilities", lambda *_a: None)
    monkeypatch.setattr(harness_main.process_mcp_hub, "aclose", _none)
    monkeypatch.setattr(harness_main.process_mcp_runner, "aclose", _none)
    return services
