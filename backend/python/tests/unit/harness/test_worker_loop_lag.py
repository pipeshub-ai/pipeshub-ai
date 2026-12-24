"""The harness worker watches its event loop from before the first claim until its runs have drained.

``run_worker`` is driven from start to its end with every outside service stubbed (``tests.support.harness_worker``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import threading
import time

import pytest

from app import harness_main
from app.utils import loop_lag_monitor
from tests.support.eventually import until
from tests.support.harness_worker import LOGGER, Closable, stub_worker

_WARN_SECONDS = "INDEXING_LOOP_LAG_WARN_SECONDS"


def _watching() -> str | None:
    """The name of the monitor of this thread's loop, None when nothing watches it."""
    monitor = loop_lag_monitor._monitors.get(threading.get_ident())
    return monitor.name if monitor is not None else None


class _Driver:
    def __init__(self, **_: object) -> None:
        pass


class _Claimer(Closable):
    """Claims nothing: records who watches the loop at its start and stop, and sends the SIGTERM once it serves."""

    seen: list[str | None]

    def __init__(self, **_: object) -> None:
        pass

    def start(self) -> None:
        _Claimer.seen.append(_watching())
        _ = asyncio.get_running_loop().call_soon(os.kill, os.getpid(), signal.SIGTERM)

    async def stop(self) -> None:
        _Claimer.seen.append(_watching())


@pytest.fixture(autouse=True)
def _stubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    _Claimer.seen = []
    _ = stub_worker(monkeypatch)
    monkeypatch.setattr(harness_main, "RunClaimer", _Claimer)
    monkeypatch.delenv(_WARN_SECONDS, raising=False)


def _run() -> None:
    asyncio.run(asyncio.wait_for(harness_main.run_worker(driver_type=_Driver, capabilities=object()), 30))  # pyright: ignore[reportArgumentType]


def test_the_loop_is_watched_from_before_the_first_claim_through_the_drain() -> None:
    _run()
    assert _Claimer.seen == ["harness", "harness"]
    assert _watching() is None


def test_a_worker_whose_startup_fails_stops_watching(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: object) -> None:
        raise RuntimeError("startup step failed")

    monkeypatch.setattr(harness_main, "log_capabilities", boom)
    with pytest.raises(RuntimeError, match="startup step failed"):
        _run()
    assert _Claimer.seen == ["harness", "harness"]
    assert _watching() is None


def test_a_drain_that_fails_still_stops_watching(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailingDrain(_Claimer):
        async def stop(self) -> None:
            await super().stop()
            raise RuntimeError("drain failed")

    started: list[loop_lag_monitor.LoopLagMonitor] = []
    from_env = harness_main.loop_lag_monitor_from_env

    def recording(*args: object, **kwargs: object) -> loop_lag_monitor.LoopLagMonitor | None:
        monitor = from_env(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        if monitor is not None:
            started.append(monitor)
        return monitor

    monkeypatch.setattr(harness_main, "loop_lag_monitor_from_env", recording)
    monkeypatch.setattr(harness_main, "RunClaimer", _FailingDrain)
    with pytest.raises(RuntimeError, match="drain failed"):
        _run()
    assert _Claimer.seen == ["harness", "harness"]
    assert _watching() is None
    # Unregistering happens when the loop closes too; the watchdog thread ends only when the monitor is stopped.
    (monitor,) = started
    assert monitor._stop.is_set()


def test_the_setting_that_turns_the_monitors_off_holds_for_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_WARN_SECONDS, "0")
    _run()
    assert _Claimer.seen == [None, None]


def test_a_step_that_holds_the_loop_is_logged(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def reported() -> bool:
        return any("Event loop harness lagged" in message for message in caplog.messages)

    class _HoldingClaimer(_Claimer):
        def start(self) -> None:
            self.serving = asyncio.get_running_loop().create_task(self._serve())

        async def _serve(self) -> None:
            # The blocking step under test: longer than the monitor's 0.5 s interval, so its wake-up comes late.
            time.sleep(0.8)
            _ = await until(reported, timeout=5)
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setenv(_WARN_SECONDS, "0.1")
    monkeypatch.setattr(harness_main, "RunClaimer", _HoldingClaimer)
    caplog.set_level(logging.WARNING, logger=LOGGER)
    _run()
    assert reported()
