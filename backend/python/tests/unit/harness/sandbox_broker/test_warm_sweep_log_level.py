"""The broker's periodic sweep, and the removals it retries, log a Docker endpoint that does not answer at WARNING, any
other failure at ERROR with its stack (docs/logging.md, "Failures"); the event and its fields are the same."""

from __future__ import annotations

import asyncio
import logging

import docker.errors
import pytest
import requests
import urllib3

import app.sandbox_broker_main as broker_main
from app.harness.sandbox.docker_broker import (
    _Sandbox,  # pyright: ignore[reportPrivateUsage]
)
from tests.unit.harness.sandbox_broker.test_docker_broker import (
    LEASE,
    _broker_on,  # pyright: ignore[reportPrivateUsage]
    _spec,  # pyright: ignore[reportPrivateUsage]
)
from tests.unit.harness.sandbox_broker.test_docker_broker_teardown import (
    _SlowRemoveApi,  # pyright: ignore[reportPrivateUsage]
    _with,  # pyright: ignore[reportPrivateUsage]
)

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


def _proxy_failure(cause: Exception) -> Exception:
    """As requests raises it: urllib3's error is its argument, not its ``__cause__``."""
    reason = urllib3.exceptions.ProxyError("Unable to connect to proxy", cause)
    return requests.exceptions.ProxyError(urllib3.exceptions.MaxRetryError(None, "/containers/json", reason))  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def _broken_body(cause: Exception | None) -> Exception:
    """As requests raises it for an answer whose body stopped (no cause, or the read's) or is not chunked encoding."""
    failed = urllib3.exceptions.ProtocolError("Response ended prematurely")
    failed.__cause__ = cause
    return requests.exceptions.ChunkedEncodingError(failed)


def _bad_chunk() -> Exception:
    return urllib3.exceptions.InvalidChunkLength(urllib3.HTTPResponse(), b"zz")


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
        _proxy_failure(OSError("connection refused")),
        _broken_body(None),
        _broken_body(ConnectionResetError("reset by peer")),
    ],
    ids=["unreachable", "timeout", "client_never_built", "proxy_refused", "body_ended_early", "body_reset"],
)
async def test_an_unreachable_docker_endpoint_is_a_warning(
    error: Exception, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    line = await _sweep_line(error, monkeypatch, caplog)
    assert line.levelno == logging.WARNING
    assert line.exc_info is None


@pytest.mark.parametrize(
    "error",
    [
        KeyError("Id"),
        _daemon_error(),
        requests.exceptions.SSLError("certificate verify failed"),
        _proxy_failure(urllib3.exceptions.SSLError("certificate verify failed")),
        _broken_body(_bad_chunk()),
    ],
    ids=["bug", "daemon_error", "tls", "proxy_tls", "malformed_body"],
)
async def test_any_other_sweep_failure_stays_an_error_with_its_stack(
    error: Exception, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    line = await _sweep_line(error, monkeypatch, caplog)
    assert line.levelno == logging.ERROR
    assert line.exc_info is not None
    assert line.exc_info[1] is error


@pytest.mark.parametrize(
    ("error", "level"),
    [(requests.exceptions.ConnectionError("refused"), logging.WARNING), (_daemon_error(), logging.ERROR)],
    ids=["unreachable", "daemon_error"],
)
async def test_a_removal_the_sweep_retries_is_logged_by_the_same_rule(
    error: Exception, level: int, caplog: pytest.LogCaptureFixture
) -> None:
    broker = _broker_on(_with(_SlowRemoveApi(failures=1, error=error)))
    broker._sandboxes["sbx_1"] = _Sandbox("sbx_1", "ctr_1", _spec())  # pyright: ignore[reportPrivateUsage]
    _ = broker.ledger.record("k", "sbx_1", LEASE)
    with caplog.at_level(logging.INFO):
        await broker.release(type("Handle", (), {"id": "sbx_1"})())

    [line] = [r for r in caplog.records if getattr(r, "harness_event", "") == "sandbox.remove_failed"]
    assert line.getMessage() == f"sandbox.remove_failed broker=docker errorType={type(error).__name__} sandboxId=sbx_1"
    assert line.levelno == level
    assert (line.exc_info is None) is (level == logging.WARNING)
    assert broker._removals == {"sbx_1": "ctr_1"}  # pyright: ignore[reportPrivateUsage]
