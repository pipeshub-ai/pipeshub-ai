"""The broker's failed egress resync says whether the proxy was unreachable (``causeType``) or answered an error (none)."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from aiohttp import web
from aiohttp.test_utils import TestServer, unused_port

import app.sandbox_broker_main as broker_main
from harness_core.sandbox.auth import StaticBearerAuth
from harness_core.sandbox.egress import wire
from harness_core.sandbox.egress.client import RemoteEgressBindings
from harness_core.sandbox.errors import BrokerUnavailable
from harness_core.sandbox.remote.wire import error_body, status_for

if TYPE_CHECKING:
    import pytest

EVENT = "broker.egress_resync_failed"


class _Broker:
    """One quiet sweep round whose resync asks the proxy at ``url`` for its health."""

    def __init__(self, url: str, stopped: asyncio.Event) -> None:
        self._url, self._stopped = url, stopped

    async def reap_expired(self) -> int:
        return 0

    async def sweep_warm(self) -> int:
        self._stopped.set()
        return 0

    async def trim_warm(self) -> int:
        return 0

    async def fill_warm(self) -> int:
        return 0

    async def resync_egress(self) -> bool:
        bindings = RemoteEgressBindings(self._url, StaticBearerAuth("t"))
        try:
            _ = await bindings.health()
        finally:
            await bindings.aclose()
        return True


async def _resync_line(url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    monkeypatch.setattr(broker_main, "WARM_SWEEP_INTERVAL_S", 0)
    caplog.set_level(logging.INFO, logger="app.sandbox_broker")
    stopped = asyncio.Event()
    await broker_main._sweep_warm(_Broker(url, stopped), stopped)  # type: ignore[arg-type]  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    [line] = [r for r in caplog.records if getattr(r, "harness_event", "") == EVENT]
    assert line.levelno == logging.WARNING
    assert line.exc_info is None
    return line


async def test_an_unreachable_proxy_names_the_transport_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    line = await _resync_line(f"http://127.0.0.1:{unused_port()}", monkeypatch, caplog)
    assert line.getMessage() == f"{EVENT} causeType=ClientConnectorError errorType=BrokerUnavailable"


async def test_a_proxy_that_answered_an_error_has_no_cause(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def refuse(_: web.Request) -> web.Response:
        error = BrokerUnavailable("the egress proxy cannot persist the binding")
        return web.json_response(error_body(error), status=status_for(error))

    proxy = web.Application()
    _ = proxy.router.add_get(wire.HEALTH, refuse)
    async with TestServer(proxy, host="127.0.0.1") as server:
        line = await _resync_line(str(server.make_url("")), monkeypatch, caplog)
    assert line.getMessage() == f"{EVENT} errorType=BrokerUnavailable"
