"""The parsing service marks itself not ready on SIGTERM and begins its stop after a delay.

Unit tests of ``app.services.parsing.shutdown_gate`` (the handler wrapper) and of the readiness route that reads it.
The process-level test, with requests in flight across a real SIGTERM, is ``test_parsing_shutdown_gate_process.py``.
"""
import asyncio
import json
import signal
from collections.abc import Iterator
from typing import Any

import pytest

from app.services.parsing.shutdown_gate import (
    DELAY_ENV,
    INFLIGHT_ENV,
    ShutdownGate,
    drain_delay_seconds,
    inflight_drain_seconds,
    install_shutdown_gate,
)


class Recorder:
    """Stand-ins for uvicorn's handlers: each stop is recorded with whether the gate was already draining."""

    def __init__(self) -> None:
        self.gate = ShutdownGate()
        self.stops: list[tuple[str, bool]] = []
        self.events: list[str] = []  # "notice" and "stop:<signal>" in the order they ran

    def notice(self) -> None:
        self.events.append("notice")

    def handler(self, name: str) -> Any:  # noqa: ANN401
        def call(received: int, frame: Any) -> None:  # noqa: ANN401
            self.stops.append((name, self.gate.draining))
            self.events.append(f"stop:{name}")

        return call


@pytest.fixture
def handlers() -> Iterator[Recorder]:
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    recorder = Recorder()
    signal.signal(signal.SIGTERM, recorder.handler("TERM"))
    signal.signal(signal.SIGINT, recorder.handler("INT"))
    try:
        yield recorder
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def _deliver(sig: signal.Signals) -> None:
    signal.getsignal(sig)(sig, None)  # type: ignore[operator]


async def test_sigterm_marks_not_ready_before_the_stop_and_the_stop_comes_after_the_delay(handlers: Recorder) -> None:
    gate = handlers.gate
    install_shutdown_gate(gate, on_stop=handlers.notice, delay_seconds=0.2)

    assert not gate.draining
    _deliver(signal.SIGTERM)
    assert gate.draining
    assert handlers.stops == []  # the stop has not been issued yet
    await asyncio.sleep(0.05)
    assert handlers.stops == []  # still inside the delay
    await asyncio.sleep(0.4)
    assert handlers.stops == [("TERM", True)]  # issued once, with the gate already draining


async def test_no_delay_stops_at_once_as_before(handlers: Recorder) -> None:
    gate = handlers.gate
    install_shutdown_gate(gate, on_stop=handlers.notice, delay_seconds=0)

    _deliver(signal.SIGTERM)
    assert handlers.stops == [("TERM", True)]


async def test_a_second_signal_during_the_delay_stops_at_once_and_only_once(handlers: Recorder) -> None:
    gate = handlers.gate
    install_shutdown_gate(gate, on_stop=handlers.notice, delay_seconds=0.3)

    _deliver(signal.SIGTERM)
    await asyncio.sleep(0.05)  # the delayed stop is armed
    _deliver(signal.SIGTERM)
    assert handlers.stops == [("TERM", True)]
    await asyncio.sleep(0.5)
    assert handlers.stops == [("TERM", True)]  # the timer was dropped, not fired a second time


async def test_installing_twice_wraps_each_handler_once(handlers: Recorder) -> None:
    gate = handlers.gate
    install_shutdown_gate(gate, on_stop=handlers.notice, delay_seconds=0)
    install_shutdown_gate(gate, on_stop=handlers.notice, delay_seconds=0)

    _deliver(signal.SIGINT)
    assert handlers.stops == [("INT", True)]


def test_delay_and_inflight_bound_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DELAY_ENV, raising=False)
    monkeypatch.delenv(INFLIGHT_ENV, raising=False)
    assert drain_delay_seconds() == 0.0
    assert inflight_drain_seconds() is None
    monkeypatch.setenv(DELAY_ENV, "10")
    monkeypatch.setenv(INFLIGHT_ENV, "100")
    assert drain_delay_seconds() == 10.0
    assert inflight_drain_seconds() == 100.0
    for bad in ("abc", "-3", ""):
        monkeypatch.setenv(DELAY_ENV, bad)
        monkeypatch.setenv(INFLIGHT_ENV, bad)
        assert drain_delay_seconds() == 0.0
        assert inflight_drain_seconds() is None


class TestReadinessWhileDraining:
    async def test_ready_route_answers_503_draining_without_asking_docling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import httpx

        from app.parsing_main import readiness
        from app.services.parsing.shutdown_gate import get_shutdown_gate

        async def must_not_be_called(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
            raise AssertionError("a draining service answers without a call")

        monkeypatch.setattr(httpx.AsyncClient, "get", must_not_be_called)
        gate = get_shutdown_gate()
        gate.mark_draining()
        try:
            result = await readiness()
        finally:
            gate.reset()
        assert result.status_code == 503
        assert json.loads(result.body) == {"status": "draining"}

    async def test_lifespan_installs_the_gate_before_the_container_starts(self) -> None:
        import ast
        from pathlib import Path

        source = (Path(__file__).resolve().parents[2] / "app" / "parsing_main.py").read_text()
        tree = ast.parse(source)
        lifespan = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan")
        calls = [
            (n.lineno, ast.unparse(n.func)) for n in ast.walk(lifespan) if isinstance(n, ast.Call)
        ]
        lines = {name: line for line, name in calls}
        assert lines["install_shutdown_gate"] < lines["_get_initialized_container"]


async def test_the_notice_is_set_when_the_delay_ends_and_before_uvicorn_is_told(handlers: Recorder) -> None:
    # Kills the old order, where the stop notice was set at the signal: every parse during the delay was then answered
    # with the marked 503, which makes the delay useless for parse traffic.
    install_shutdown_gate(handlers.gate, on_stop=handlers.notice, delay_seconds=0.2)

    _deliver(signal.SIGTERM)
    await asyncio.sleep(0.05)
    assert handlers.events == []
    await asyncio.sleep(0.4)
    assert handlers.events == ["notice", "stop:TERM"]


async def test_with_no_delay_the_notice_and_the_stop_both_come_at_once(handlers: Recorder) -> None:
    install_shutdown_gate(handlers.gate, on_stop=handlers.notice, delay_seconds=0)

    _deliver(signal.SIGTERM)
    await asyncio.sleep(0.05)  # the notice is handed to the loop
    assert sorted(handlers.events) == ["notice", "stop:TERM"]


async def test_a_second_signal_of_the_other_kind_drops_the_pending_stop(handlers: Recorder) -> None:
    # Kills one timer slot per signal: the delayed SIGINT stop fired after the SIGTERM had begun the shutdown, which
    # uvicorn reads as a second signal and answers by skipping the lifespan shutdown.
    install_shutdown_gate(handlers.gate, on_stop=handlers.notice, delay_seconds=0.3)

    _deliver(signal.SIGINT)
    await asyncio.sleep(0.05)
    _deliver(signal.SIGTERM)
    await asyncio.sleep(0.6)
    assert [e for e in handlers.events if e.startswith("stop:")] == ["stop:TERM"]


class TestInflightBoundReachesUvicorn:
    @pytest.mark.parametrize(("env", "expected"), [("100", 100), ("0.5", 1), ("", None), ("abc", None)])
    def test_run_passes_the_bound(self, monkeypatch: pytest.MonkeyPatch, env: str, expected: int | None) -> None:
        from unittest.mock import patch

        from app import parsing_main

        monkeypatch.setenv(INFLIGHT_ENV, env)
        with patch("app.parsing_main.uvicorn.run") as run:
            parsing_main.run(host="127.0.0.1", port=1, workers=1)
        assert run.call_args.kwargs["timeout_graceful_shutdown"] == expected


async def test_a_second_ctrl_c_during_the_delay_forces_the_quit(handlers: Recorder) -> None:
    # Kills a second SIGINT that only begins the graceful stop: before the gate, two Ctrl-C made uvicorn force-exit.
    install_shutdown_gate(handlers.gate, on_stop=handlers.notice, delay_seconds=0.5)

    _deliver(signal.SIGINT)
    await asyncio.sleep(0.05)
    _deliver(signal.SIGINT)
    assert handlers.stops == [("INT", True), ("INT", True)]  # begin, then escalate: uvicorn reads that as force
    await asyncio.sleep(0.8)
    assert len(handlers.stops) == 2  # the pending stop did not fire again
