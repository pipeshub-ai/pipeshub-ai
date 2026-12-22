"""The broker's periodic sweep logs a Docker endpoint that does not answer at WARNING, any other failure at ERROR with
its stack (docs/logging.md, "Failures"); the event and its fields are the same."""

from __future__ import annotations

import asyncio
import logging

import docker.errors
import pytest
import requests

import app.sandbox_broker_main as broker_main

EVENT = "broker.warm_sweep_failed"


class _Broker:
    """A broker whose warm sweep fails once, then ends the loop."""

    def __init__(self, error: Exception, stopped: asyncio.Event) -> None:
        self._error, self._stopped = error, stopped

    async def reap_expired(self) -> int:
        return 0

    async def sweep_warm(self) -> int:
        self._stopped.set()
        raise self._error


def _caused(error: Exception, cause: Exception) -> Exception:
    error.__cause__ = cause
    return error


def _daemon_error() -> docker.errors.APIError:
    response = requests.Response()
    response.status_code = 500
    return docker.errors.APIError("500", response=response, explanation="driver failed")


async def _sweep_line(
    error: Exception, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> logging.LogRecord:
    monkeypatch.setattr(broker_main, "WARM_SWEEP_INTERVAL_S", 0)
    caplog.set_level(logging.INFO, logger="app.sandbox_broker")
    stopped = asyncio.Event()
    await broker_main._sweep_warm(_Broker(error, stopped), stopped)  # type: ignore[arg-type]  # pyright: ignore[reportPrivateUsage]
    [line] = [r for r in caplog.records if getattr(r, "harness_event", "") == EVENT]
    assert line.getMessage() == f"{EVENT} errorType={type(error).__name__}"
    return line


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError("connection refused"),
        requests.exceptions.ReadTimeout("read timed out"),
        _caused(docker.errors.DockerException("no server version"), requests.exceptions.ConnectionError("refused")),
    ],
    ids=["unreachable", "timeout", "client_never_built"],
)
async def test_an_unreachable_docker_endpoint_is_a_warning(
    error: Exception, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    line = await _sweep_line(error, monkeypatch, caplog)
    assert line.levelno == logging.WARNING
    assert line.exc_info is None


@pytest.mark.parametrize(
    "error",
    [KeyError("Id"), _daemon_error(), requests.exceptions.SSLError("certificate verify failed")],
    ids=["bug", "daemon_error", "tls"],
)
async def test_any_other_sweep_failure_stays_an_error_with_its_stack(
    error: Exception, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    line = await _sweep_line(error, monkeypatch, caplog)
    assert line.levelno == logging.ERROR
    assert line.exc_info is not None
    assert line.exc_info[1] is error
