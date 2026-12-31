"""tests/support/harness_worker.py: ``run_worker`` serves to a SIGTERM with no outside service, and the broker clients
it hands out hold the sessions ``open`` leaves them with."""

from __future__ import annotations

import asyncio
import os
import signal
from typing import Any

import aiohttp
import pytest

from app import harness_main
from harness_core.sandbox.ports import close_broker
from tests.support.harness_worker import (
    BROKER_URL,
    Closable,
    StubServices,
    opened_provider,
    stub_worker,
)


async def test_an_opened_provider_holds_a_session_per_broker_until_it_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[aiohttp.ClientSession] = []
    init = aiohttp.ClientSession.__init__

    def tracking(self: aiohttp.ClientSession, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(aiohttp.ClientSession, "__init__", tracking)

    provider = opened_provider(BROKER_URL)

    assert len(created) == 2, "a primary and a fallback broker client"
    assert not any(session.closed for session in created)
    await close_broker(provider.broker)
    assert all(session.closed for session in created)


def test_the_stubbed_worker_serves_until_sigterm(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[object] = []

    class _Claimer(Closable):
        def __init__(self, **_: object) -> None:
            pass

        def start(self) -> None:
            started.append(self)
            _ = asyncio.get_running_loop().call_soon(os.kill, os.getpid(), signal.SIGTERM)

    class _Driver:
        def __init__(self, **_: object) -> None:
            pass

    services = stub_worker(monkeypatch)
    monkeypatch.setattr(harness_main, "RunClaimer", _Claimer)

    asyncio.run(asyncio.wait_for(harness_main.run_worker(driver_type=_Driver, capabilities=object()), 10))  # pyright: ignore[reportArgumentType]

    assert len(started) == 1
    assert isinstance(services, StubServices)
    assert services.config.closed == 1, "the configuration service's change listener would outlive the shutdown"


def test_a_worker_whose_drain_fails_still_closes_its_configuration_service(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Claimer(Closable):
        def __init__(self, **_: object) -> None:
            pass

        def start(self) -> None:
            _ = asyncio.get_running_loop().call_soon(os.kill, os.getpid(), signal.SIGTERM)

        async def stop(self) -> None:
            raise RuntimeError("drain failed")

    class _Driver:
        def __init__(self, **_: object) -> None:
            pass

    services = stub_worker(monkeypatch)
    monkeypatch.setattr(harness_main, "RunClaimer", _Claimer)
    # The failed drain skips the engines' own close: none are joined, so nothing of theirs is left behind.
    monkeypatch.setattr(harness_main, "engine_runs_enabled", lambda: False)

    with pytest.raises(RuntimeError, match="drain failed"):
        asyncio.run(asyncio.wait_for(harness_main.run_worker(driver_type=_Driver, capabilities=object()), 10))  # pyright: ignore[reportArgumentType]

    assert services.config.closed == 1
