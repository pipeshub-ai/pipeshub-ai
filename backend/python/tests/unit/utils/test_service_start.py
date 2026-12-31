"""A service that is still starting answers that it is alive, never that it is ready."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.utils.service_start import ServiceStart, StartGate, serve_while_starting
from tests.support.eventually import until
from tests.support.log_capture import failure_line, logged_line

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

LOG = logging.getLogger("service-start-test")


async def _get(start: ServiceStart, path: str) -> tuple[int, str]:
    app = Starlette(routes=[Route("/health", lambda _r: PlainTextResponse("served")), Route("/work", lambda _r: PlainTextResponse("served"))])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=StartGate(app, start)), base_url="http://t") as client:
        answer = await client.get(path)
    return answer.status_code, answer.text


async def test_alive_at_once_and_ready_only_after_the_start() -> None:
    start, go = ServiceStart("t"), asyncio.Event()
    start.at("consumers")

    @asynccontextmanager
    async def lifespan(_app: object) -> AsyncGenerator[None, None]:
        await go.wait()
        yield

    async with serve_while_starting(lifespan, start, LOG)(object()):
        assert await _get(start, "/health/live") == (200, '{"status":"alive"}')
        for path in ("/health", "/work"):
            status, body = await _get(start, path)
            assert status == 503 and '"status":"starting"' in body and '"step":"consumers"' in body
        go.set()
        assert await until(lambda: start.ready)
        assert await _get(start, "/health") == (200, "served")
        assert await _get(start, "/health/live") == (200, '{"status":"alive"}')


async def test_a_stop_during_the_start_cancels_it_and_lets_it_clean_up() -> None:
    start, undone = ServiceStart("t"), []

    @asynccontextmanager
    async def lifespan(_app: object) -> AsyncGenerator[None, None]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            undone.append(True)
            raise
        yield

    async with asyncio.timeout(5), serve_while_starting(lifespan, start, LOG)(object()):
        await asyncio.sleep(0)
    assert undone == [True] and not start.ready


async def test_a_failed_start_stops_the_process_and_is_never_healthy(caplog: pytest.LogCaptureFixture) -> None:
    start, stopped = ServiceStart("t"), asyncio.Event()

    @asynccontextmanager
    async def lifespan(_app: object) -> AsyncGenerator[None, None]:
        raise RuntimeError(" ".join(("no", "store")))  # in no source line a stack would quote
        yield

    with pytest.raises(RuntimeError, match="no store"):
        async with serve_while_starting(lifespan, start, LOG, stop_process=stopped.set)(object()):
            await asyncio.wait_for(stopped.wait(), 5)
            assert (await _get(start, "/health/live"))[0] == 503
            status, body = await _get(start, "/health")
            assert status == 503 and "start_failed" in body
    assert failure_line(caplog.records, "service.start.failed", "internal", logging.ERROR, "no store")["step"] == "process"


async def test_a_start_that_hangs_is_reported_once_and_is_no_longer_alive(caplog: pytest.LogCaptureFixture) -> None:
    looks: list[bool] = []

    class Watched(ServiceStart):
        @property
        def stalled(self) -> bool:
            looks.append(super().stalled)
            return looks[-1]

    start = Watched("t", stalled_after_s=0.02)
    start.at("consumers")

    @asynccontextmanager
    async def lifespan(_app: object) -> AsyncGenerator[None, None]:
        await asyncio.Event().wait()
        yield

    async with serve_while_starting(lifespan, start, LOG)(object()):
        assert await until(lambda: "service.start.stalled" in caplog.text)
        seen = sum(looks)
        assert await until(lambda: sum(looks) > seen + 1)  # the watch has looked again at the same step
        status, body = await _get(start, "/health/live")
        assert status == 503 and "start_stalled" in body
        assert (await _get(start, "/health"))[0] == 503
    assert logged_line(caplog.records, logging.ERROR, "service.start.stalled").step == "consumers"


async def test_a_failure_while_serving_is_not_a_failed_start() -> None:
    start = ServiceStart("t")

    @asynccontextmanager
    async def lifespan(_app: object) -> AsyncGenerator[None, None]:
        yield
        raise RuntimeError("shutdown")

    with pytest.raises(RuntimeError, match="shutdown"):
        async with serve_while_starting(lifespan, start, LOG, stop_process=lambda: pytest.fail("stopped"))(object()):
            assert await until(lambda: start.ready)
    assert not start.failed
