"""Fixtures for the Taskade connector behaviour tests (fakes live in taskade_behaviour_fakes)."""

import socket

import httpx
import pytest
from taskade_behaviour_fakes import (
    FakeConfigService,
    FakeProcessor,
    FakeTaskade,
    build_connector,
)

from app.connectors.sources.taskade.connector import TaskadeConnector
from app.sources.client.http import address_guard


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any attempt to reach a real host fails the test instead of leaving the machine."""
    real_connect = socket.socket.connect

    def _guarded(self: socket.socket, address: object) -> None:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError(f"test tried to reach the network: {address!r}")
        real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", _guarded)


@pytest.fixture
def taskade(monkeypatch: pytest.MonkeyPatch) -> FakeTaskade:
    """The fake Taskade API, served under the connector's real HTTP client."""
    fake = FakeTaskade()

    def _client(**kwargs: object) -> httpx.AsyncClient:
        kwargs.pop("allow_private", None)
        kwargs.pop("resilience", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(fake.handler), **kwargs)

    monkeypatch.setattr(address_guard, "guarded_async_client", _client)
    return fake


@pytest.fixture
def processor() -> FakeProcessor:
    return FakeProcessor()


@pytest.fixture
def config() -> FakeConfigService:
    return FakeConfigService()


@pytest.fixture
def connector(taskade: FakeTaskade, processor: FakeProcessor, config: FakeConfigService) -> TaskadeConnector:
    return build_connector(processor, config)
