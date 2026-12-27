"""The harness worker stops the ``RunUsagePort`` it started however it exits: a startup step that fails, or a drained stop.

``run_worker`` is driven from start to its end with every outside service stubbed (``stubbed_worker``).
"""

from __future__ import annotations

import asyncio
import os
import signal
from typing import TYPE_CHECKING, override

import pytest

from app import harness_main
from app.harness.livebus_node import NodeLiveBus
from app.harness.run_usage import RunUsagePort
from tests.unit.harness.test_r46lane_fu3_worker_closes_sessions import (  # noqa: F401 - the fixtures
    _Claimer,
    _Driver,
    sessions,
    stubbed_worker,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_EVENTS: list[str] = []


class _Usage(RunUsagePort):
    @override
    async def start(self, config_service: object) -> None:
        _EVENTS.append("usage.start")

    @override
    async def stop(self) -> None:
        _EVENTS.append("usage.stop")


class _QuietClaimer(_Claimer):
    """Claims nothing; its stop is recorded."""

    @override
    def start(self) -> None:
        _EVENTS.append("claimer.start")

    @override
    async def stop(self) -> None:
        _EVENTS.append("claimer.stop")


class _SigtermClaimer(_QuietClaimer):
    """The operator's SIGTERM as soon as the worker serves."""

    @override
    def start(self) -> None:
        super().start()
        asyncio.get_running_loop().call_soon(os.kill, os.getpid(), signal.SIGTERM)


def _boom(*_: object, **__: object) -> None:
    raise RuntimeError("startup step failed")


@pytest.fixture
def usage(monkeypatch: pytest.MonkeyPatch) -> _Usage:
    _EVENTS.clear()
    port = _Usage()
    monkeypatch.setattr(harness_main, "run_usage", lambda: port)
    return port


def _run() -> None:
    async def serve() -> None:
        await asyncio.wait_for(harness_main.run_worker(driver_type=_Driver, capabilities=object()), 30)  # pyright: ignore[reportArgumentType]

    asyncio.run(serve())


@pytest.mark.usefixtures("stubbed_worker", "sessions", "usage")
@pytest.mark.parametrize(
    "failing",
    [
        # Long before the first claim (an invalid policy store setting raises here).
        "RunPolicies",
        # After the claimer has started.
        "log_capabilities",
    ],
)
def test_a_worker_whose_startup_fails_stops_the_run_usage_it_started(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    monkeypatch.setattr(harness_main, "RunClaimer", _QuietClaimer)
    monkeypatch.setattr(harness_main, failing, _boom)
    with pytest.raises(RuntimeError, match="startup step failed"):
        _run()
    assert _EVENTS.count("usage.start") == _EVENTS.count("usage.stop"), _EVENTS


@pytest.mark.usefixtures("stubbed_worker", "sessions", "usage")
def test_a_drained_worker_starts_run_usage_before_the_first_claim_and_stops_it_after_the_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harness_main, "RunClaimer", _SigtermClaimer)
    _run()
    assert _EVENTS == ["usage.start", "claimer.start", "claimer.stop", "usage.stop"]


@pytest.mark.usefixtures("stubbed_worker", "sessions", "usage")
@pytest.mark.parametrize(("mode", "node"), [("postgres", True), ("standalone", False)])
def test_a_worker_publishes_live_text_and_command_output_where_node_reads_them(
    monkeypatch: pytest.MonkeyPatch, mode: str, node: bool
) -> None:
    """The live bus: without a Redis server both channels go to Node, for the loop's runs and the engines'."""
    given: dict[str, dict[str, object]] = {}

    def keeping(name: str, build: Callable[..., object]) -> Callable[..., object]:
        def built(*args: object, **kwargs: object) -> object:
            given[name] = kwargs
            return build(*args, **kwargs)

        return built

    monkeypatch.setenv("REDIS_MODE", mode)
    monkeypatch.setattr(harness_main, "RunClaimer", _SigtermClaimer)
    for name in ("PipesHubRuntimeAssembler", "engine_worker"):
        monkeypatch.setattr(harness_main, name, keeping(name, getattr(harness_main, name)))

    async def serve() -> None:
        driver = keeping("driver", _Driver)
        await asyncio.wait_for(harness_main.run_worker(driver_type=driver, capabilities=object()), 30)  # pyright: ignore[reportArgumentType]

    asyncio.run(serve())
    chat = given["driver"]["live"]
    activity = [given[name]["activity"] for name in ("PipesHubRuntimeAssembler", "engine_worker")]
    assert isinstance(chat, NodeLiveBus) is node
    assert [isinstance(bus, NodeLiveBus) for bus in activity] == [node, node]
    if node:
        assert activity[0] is activity[1] is not chat
