"""The broker's periodic sweep, and the removals and copy-outs it retries, log a Docker endpoint that does not answer
at WARNING, any other failure at ERROR with its stack (docs/logging.md, "Failures"); the event and its fields are the same."""

from __future__ import annotations

import asyncio
import http.client
import io
import logging
from typing import TYPE_CHECKING, cast

import docker.errors
import pytest
import requests
import urllib3

import app.sandbox_broker_main as broker_main
from app.harness.sandbox.docker_broker import (
    _Sandbox,  # pyright: ignore[reportPrivateUsage]
)
from harness_core.sandbox.errors import SandboxReleaseIncomplete
from tests.unit.harness.sandbox_broker.test_docker_broker import (
    LEASE,
    _broker_on,  # pyright: ignore[reportPrivateUsage]
    _FakeApi,  # pyright: ignore[reportPrivateUsage]
    _spec,  # pyright: ignore[reportPrivateUsage]
)
from tests.unit.harness.sandbox_broker.test_docker_broker_teardown import (
    _SlowRemoveApi,  # pyright: ignore[reportPrivateUsage]
    _with,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    import socket

EVENT = "broker.warm_sweep_failed"
_OVERLONG = b"0" * (2**16 + 1)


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


class _Wire(io.BytesIO):
    """The bytes of an answer, standing in for the socket too; ``reset`` fails the read after the last of them."""

    def __init__(self, sent: bytes, *, reset: bool) -> None:
        super().__init__(sent)
        self._reset = reset

    def makefile(self, *_: object) -> _Wire:
        return self

    def readline(self, size: int | None = -1, /) -> bytes:
        line = super().readline(size)
        if not line and self._reset:
            raise ConnectionResetError("reset by peer")
        return line


def _broken_head(sent: bytes) -> Exception:
    """What requests raises for an answer with no usable status line or headers, or none at all (``b""``)."""
    raw = http.client.HTTPResponse(cast("socket.socket", _Wire(sent, reset=False)), method="GET")
    with pytest.raises(http.client.HTTPException) as failed:
        raw.begin()
    # urllib3 hands on what http.client raised as an argument, without a cause.
    return requests.exceptions.ConnectionError(urllib3.exceptions.ProtocolError("Connection aborted.", failed.value))


def _broken_body(body: bytes, *, framing: str = "Transfer-Encoding: chunked", reset: bool = False) -> Exception:
    """What requests raises, through http.client and urllib3, when it reads ``body``."""
    wire = _Wire(f"HTTP/1.1 200 OK\r\n{framing}\r\n\r\n".encode() + body, reset=reset)
    raw = http.client.HTTPResponse(cast("socket.socket", wire), method="GET")
    raw.begin()
    response = requests.Response()
    response.raw = urllib3.HTTPResponse(raw, headers=dict(raw.getheaders()), preload_content=False, original_response=raw)
    with pytest.raises(requests.exceptions.ChunkedEncodingError) as failed:
        _ = response.content
    return failed.value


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
        _broken_head(b""),
        _broken_body(b"40\r\n[{"),
        _broken_body(b"2\r\n[{\r\n"),
        _broken_body(b"[{", framing="Content-Length: 64"),
        _broken_body(b"2\r\n[{\r\n", reset=True),
    ],
    ids=[
        "unreachable",
        "timeout",
        "client_never_built",
        "proxy_refused",
        "closed_before_an_answer",
        "body_ended_in_a_chunk",
        "body_ended_between_chunks",
        "body_shorter_than_its_length",
        "body_reset",
    ],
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
        _broken_head(b"NOT HTTP\r\n\r\n"),
        _broken_head(b"HTTP/1.1 200 OK\r\nX: " + _OVERLONG),
        _broken_body(b"zz\r\n[{\r\n"),
        _broken_body(_OVERLONG),
        _broken_body(b"0\r\n" + _OVERLONG),
    ],
    ids=[
        "bug",
        "daemon_error",
        "tls",
        "proxy_tls",
        "bad_status_line",
        "overlong_header",
        "bad_chunk_size",
        "overlong_chunk_size",
        "overlong_trailer",
    ],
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


class _NoArchiveApi(_FakeApi):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def get_archive(self, *_: object) -> None:
        raise self._error


@pytest.mark.parametrize(
    ("error", "swept", "level"),
    [
        (requests.exceptions.ConnectionError("refused"), True, logging.WARNING),
        (_daemon_error(), True, logging.ERROR),
        (requests.exceptions.ConnectionError("refused"), False, logging.ERROR),
    ],
    ids=["sweep_unreachable", "sweep_daemon_error", "release_unreachable"],
)
async def test_a_copy_out_the_sweep_retries_is_logged_by_the_same_rule_and_a_releases_stays_an_error(
    error: Exception, swept: bool, level: int, caplog: pytest.LogCaptureFixture
) -> None:
    broker = _broker_on(_with(_NoArchiveApi(error)))
    broker._sandboxes["sbx_1"] = _Sandbox("sbx_1", "ctr_1", _spec(), copied=(("home", "/home/agent"),))  # pyright: ignore[reportPrivateUsage]
    _ = broker.ledger.record("k", "sbx_1", LEASE)
    with caplog.at_level(logging.INFO):
        if swept:
            broker.ledger.keep_warm("sbx_1", 0)
            assert await broker.sweep_warm() == 0
        else:
            with pytest.raises(SandboxReleaseIncomplete):
                await broker.release(type("Handle", (), {"id": "sbx_1"})())

    [line] = [r for r in caplog.records if getattr(r, "harness_event", "") == "sandbox.copy_out_failed"]
    assert line.levelno == level
    assert (line.exc_info is None) is (level == logging.WARNING)
    assert "sbx_1" in broker._sandboxes  # pyright: ignore[reportPrivateUsage]
