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

    def capture_timers(self, loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch) -> None:
        """Hold the gate's delay timers instead of running them, so a test decides when a delay ends (no sleeps)."""
        self.timers: list[tuple[float, Any, tuple]] = []
        monkeypatch.setattr(loop, "call_later", lambda delay, callback, *args: self.timers.append((delay, callback, args)))

    def fire_timers(self) -> None:
        due, self.timers = self.timers, []
        for _, callback, args in due:
            callback(*args)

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


async def settle() -> None:
    """Let the callbacks the signal handler handed to the loop run."""
    for _ in range(3):
        await asyncio.sleep(0)


def _deliver(sig: signal.Signals) -> None:
    signal.getsignal(sig)(sig, None)  # type: ignore[operator]


async def test_sigterm_marks_not_ready_before_the_stop_and_the_stop_comes_after_the_delay(
    handlers: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = handlers.gate
    handlers.capture_timers(asyncio.get_running_loop(), monkeypatch)
    install_shutdown_gate(gate, delay_seconds=0.2)

    assert not gate.draining
    _deliver(signal.SIGTERM)
    assert gate.draining
    await settle()
    assert handlers.stops == []  # the stop has not been issued: the delay timer is armed, not due
    assert [delay for delay, _, _ in handlers.timers] == [0.2]
    handlers.fire_timers()  # the delay ends
    assert handlers.stops == [("TERM", True)]  # issued once, with the gate already draining


async def test_no_delay_stops_at_once_as_before(handlers: Recorder) -> None:
    gate = handlers.gate
    install_shutdown_gate(gate, on_stop=handlers.notice, delay_seconds=0)

    _deliver(signal.SIGTERM)
    assert handlers.stops == [("TERM", True)]


async def test_a_second_signal_during_the_delay_stops_at_once_and_only_once(
    handlers: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers.capture_timers(asyncio.get_running_loop(), monkeypatch)
    install_shutdown_gate(handlers.gate, delay_seconds=0.3)

    _deliver(signal.SIGTERM)
    await settle()  # the delayed stop is armed
    _deliver(signal.SIGTERM)
    assert handlers.stops == [("TERM", True)]
    handlers.fire_timers()
    assert handlers.stops == [("TERM", True)]  # the timer found the stop already issued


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
    for bad in ("abc", "-3", "", "inf", "nan", "1e309"):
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

    async def test_a_stop_during_the_docling_call_answers_503_not_ready(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import httpx

        from app.parsing_main import readiness
        from app.services.parsing.shutdown_gate import get_shutdown_gate

        gate = get_shutdown_gate()

        async def docling_ok_while_the_stop_lands(*_a: Any, **_k: Any) -> httpx.Response:  # noqa: ANN401
            gate.mark_draining()
            return httpx.Response(200)

        monkeypatch.setattr(httpx.AsyncClient, "get", docling_ok_while_the_stop_lands)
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


async def test_the_notice_is_set_when_the_delay_ends_and_before_uvicorn_is_told(
    handlers: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kills the old order, where the stop notice was set at the signal: every parse during the delay was then answered
    # with the marked 503, which makes the delay useless for parse traffic.
    handlers.capture_timers(asyncio.get_running_loop(), monkeypatch)
    install_shutdown_gate(handlers.gate, on_stop=handlers.notice, delay_seconds=0.2)

    _deliver(signal.SIGTERM)
    await settle()
    assert handlers.events == []
    handlers.fire_timers()
    assert handlers.events == ["notice", "stop:TERM"]


async def test_with_no_delay_the_notice_and_the_stop_both_come_at_once(handlers: Recorder) -> None:
    install_shutdown_gate(handlers.gate, on_stop=handlers.notice, delay_seconds=0)

    _deliver(signal.SIGTERM)
    await settle()  # the notice is handed to the loop
    assert sorted(handlers.events) == ["notice", "stop:TERM"]


async def test_a_second_signal_of_the_other_kind_drops_the_pending_stop(
    handlers: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kills one timer slot per signal: the delayed SIGINT stop fired after the SIGTERM had begun the shutdown, which
    # uvicorn reads as a second signal and answers by skipping the lifespan shutdown.
    handlers.capture_timers(asyncio.get_running_loop(), monkeypatch)
    install_shutdown_gate(handlers.gate, on_stop=handlers.notice, delay_seconds=0.3)

    _deliver(signal.SIGINT)
    await settle()
    _deliver(signal.SIGTERM)
    handlers.fire_timers()
    assert [e for e in handlers.events if e.startswith("stop:")] == ["stop:TERM"]


class TestInflightBoundReachesUvicorn:
    @pytest.mark.parametrize(("env", "expected"), [("100", 100), ("16.5", 16), ("", None), ("abc", None), ("inf", None)])
    def test_run_passes_the_bound(self, monkeypatch: pytest.MonkeyPatch, env: str, expected: int | None) -> None:
        from unittest.mock import patch

        from app import parsing_main

        monkeypatch.setenv(INFLIGHT_ENV, env)
        monkeypatch.setenv("PARSING_DRAIN_ANSWER_SECONDS", "1")
        with patch("app.parsing_main.uvicorn.run") as run:
            parsing_main.run(host="127.0.0.1", port=1, workers=1)
        assert run.call_args.kwargs["timeout_graceful_shutdown"] == expected


async def test_a_second_ctrl_c_during_the_delay_forces_the_quit(
    handlers: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kills a second SIGINT that only begins the graceful stop: before the gate, two Ctrl-C made uvicorn force-exit.
    handlers.capture_timers(asyncio.get_running_loop(), monkeypatch)
    install_shutdown_gate(handlers.gate, on_stop=handlers.notice, delay_seconds=0.5)

    _deliver(signal.SIGINT)
    await settle()
    _deliver(signal.SIGINT)
    assert handlers.stops == [("INT", True), ("INT", True)]  # begin, then escalate: uvicorn reads that as force
    handlers.fire_timers()
    assert len(handlers.stops) == 2  # the pending stop did not fire again


class TestInflightBoundMustLeaveRoomForTheAnswer:
    @pytest.mark.parametrize(("bound", "answer"), [("30", "60"), ("64", "60"), ("65", "60"), ("69", "60"), ("1", "")])
    def test_a_bound_that_ends_before_the_answer_window_is_refused_at_start(
        self, monkeypatch: pytest.MonkeyPatch, bound: str, answer: str
    ) -> None:
        from app import parsing_main

        monkeypatch.setenv(INFLIGHT_ENV, bound)
        monkeypatch.setenv("PARSING_DRAIN_ANSWER_SECONDS", answer)
        with pytest.raises(ValueError, match="PARSING_DRAIN_INFLIGHT_SECONDS"):
            parsing_main._graceful_shutdown_seconds()

    def test_valid_combinations_and_an_unset_bound_pass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app import parsing_main

        monkeypatch.setenv("PARSING_DRAIN_ANSWER_SECONDS", "60")
        monkeypatch.setenv(INFLIGHT_ENV, "100")
        assert parsing_main._graceful_shutdown_seconds() == 100
        monkeypatch.setenv(INFLIGHT_ENV, "70")  # answer 60 + cancel wait 5 + margin 5
        assert parsing_main._graceful_shutdown_seconds() == 70
        monkeypatch.delenv(INFLIGHT_ENV)
        assert parsing_main._graceful_shutdown_seconds() is None

    def test_env_template_states_the_minimum_the_start_check_enforces(self) -> None:
        """The documented floor is the one ``_graceful_shutdown_seconds`` checks, so a value set from the template starts."""
        import re
        from pathlib import Path

        from app import parsing_main
        from app.services.parsing.drain import (
            CANCEL_CLEANUP_WAIT_S,
            DEFAULT_DRAIN_ANSWER_SECONDS,
        )

        template = (Path(__file__).resolve().parents[3] / "env.template").read_text()
        floor = int(CANCEL_CLEANUP_WAIT_S + parsing_main.DRAIN_BOUND_MARGIN_SECONDS)
        assert re.search(rf"at least\s+#?\s*PARSING_DRAIN_ANSWER_SECONDS \+ {floor}\b", template), floor
        assert f"({int(DEFAULT_DRAIN_ANSWER_SECONDS) + floor} with the default answer window)" in template
