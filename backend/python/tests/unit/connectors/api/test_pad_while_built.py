"""A connector download that is slow to build is padded so indexing keeps waiting for it (app/connectors/api/padded_stream.py).

Every case runs on a real uvicorn server behind the connectors service's http middleware, read by the indexer's own
client with its limits shortened: what the client makes of a cut or ended response depends on both.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from contextvars import ContextVar
from typing import TYPE_CHECKING

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from tenacity import stop_after_attempt

from app.api.middlewares.service_auth import install_service_auth
from app.connectors.api import padded_stream
from app.connectors.api.padded_stream import pad_while_built
from app.connectors.core.base.error.stream_errors import STREAM_PADDED_HEADER
from app.services.messaging import config as messaging_config
from app.utils import api_call
from app.utils.api_call import ApiCallError, ApiCallTimedOut, make_api_call
from tests.support.eventually import until
from tests.support.log_capture import logged_line
from tests.support.settle import settle
from tests.unit.services.messaging.spool_support import spool  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

BODY = json.dumps({"blocks": [{"data": "x" * 100}], "block_groups": []}).encode()
READ_S, TOTAL_S, HEAD_S = 1.0, 1.5, 0.3


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", READ_S)
    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", TOTAL_S)
    monkeypatch.setattr(padded_stream, "HEAD_WAIT_S", HEAD_S)
    monkeypatch.setattr(padded_stream, "KEEPALIVE_S", 0.2)
    return monkeypatch


@pytest.fixture
def patient_limits(limits: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """For a test whose padded downloads must outlive the refused ones: a busy host that stalls the loop for a second
    or two must not time the padded ones out as well."""
    limits.setattr(api_call, "_CALL_SOCK_READ_S", 5.0)
    limits.setattr(api_call, "_CALL_TOTAL_S", 6.0)
    return limits


@contextlib.asynccontextmanager
async def served(build: Callable[[str], Coroutine[object, object, Response]]) -> AsyncIterator[str]:
    app = FastAPI()
    install_service_auth(app, {"/s"})

    @app.get("/s")
    async def stream(request: Request, key: str = "", cid: str = "c-1") -> Response:
        return await pad_while_built(
            request, build(key), connector_id=cid, record_id="r-1", logger=logging.getLogger(__name__),
        )

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical", lifespan="off"))
    running = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 -- uvicorn offers no event for it
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/s"
    finally:
        server.should_exit = True
        server.force_exit = True
        await running


def blocks() -> StreamingResponse:
    async def body() -> AsyncIterator[bytes]:
        yield BODY

    return StreamingResponse(body(), media_type="application/octet-stream")


class Build:
    """A connector's build: takes ``seconds`` (or until ``release``), then answers or raises. Records how it ended."""

    def __init__(self, seconds: float, error: Exception | None = None, release: asyncio.Event | None = None) -> None:
        self.seconds, self.error, self.release = seconds, error, release
        self.cancelled = asyncio.Event()
        self.started = asyncio.Event()
        self.failed = asyncio.Event()

    async def __call__(self, _key: str = "") -> Response:
        self.started.set()
        try:
            await (self.release.wait() if self.release else asyncio.sleep(self.seconds))
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        if self.error:
            self.failed.set()
            raise self.error
        return blocks()


async def download(url: str) -> dict:
    return await make_api_call(url, "t", spool_body=True)


def test_the_limits_are_in_the_order_the_padding_relies_on() -> None:
    assert padded_stream.HEAD_WAIT_S < api_call._CALL_SOCK_READ_S
    assert padded_stream.KEEPALIVE_S < api_call._CALL_SOCK_READ_S
    assert padded_stream.QUIET_S > api_call._CALL_SOCK_READ_S
    assert padded_stream.MAX_BUILD_S + api_call._CALL_SOCK_READ_S < messaging_config.messaging_env.record_processing_timeout


async def test_a_quick_build_is_returned_unchanged(limits) -> None:
    async with served(Build(0)) as url:
        got = await download(url)
    assert got["data"] == BODY


async def test_a_build_past_both_client_limits_arrives_whole(limits) -> None:
    async with served(Build(TOTAL_S + 1)) as url:
        got = await download(url)
    assert got["data"].startswith(b" ")
    assert json.loads(got["data"]) == json.loads(BODY)


async def test_an_early_failure_keeps_its_status_and_retry_after(limits) -> None:
    error = HTTPException(429, "slow down", headers={"Retry-After": "7"})
    async with served(Build(0, error)) as url:
        with pytest.raises(ApiCallError) as raised:
            await make_api_call.retry_with(stop=stop_after_attempt(1), reraise=True)(url, "t", spool_body=True)
    assert (raised.value.status_code, raised.value.retry_after_seconds) == (429, 7)


@pytest.mark.parametrize("case", ["rate_limited", "crash", "cap"])
async def test_a_late_failure_is_a_stall_and_never_a_body(limits, case: str) -> None:
    error = {"rate_limited": HTTPException(429, "slow down"), "crash": RuntimeError("boom"), "cap": None}[case]
    if case == "cap":
        limits.setattr(padded_stream, "MAX_BUILD_S", 0.8)
    build = Build(60 if case == "cap" else 0.8, error)
    async with served(build) as url:
        with pytest.raises(ApiCallTimedOut) as raised:
            await download(url)
        assert raised.value.retryable is False
    assert padded_stream._padded == {}


@pytest.fixture
def response_ended(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Set when the server is done with a padded response."""
    ended = asyncio.Event()
    padded_body = padded_stream._padded_body

    async def watched(*args: object) -> AsyncIterator[bytes]:
        try:
            async for chunk in padded_body(*args):
                yield chunk
        finally:
            ended.set()

    monkeypatch.setattr(padded_stream, "_padded_body", watched)
    return ended


async def test_a_failed_build_frees_its_response_when_the_client_hangs_up(limits, response_ended, caplog) -> None:
    async with served(Build(0.8, RuntimeError("late"))) as url:
        with pytest.raises(ApiCallTimedOut):
            await download(url)
        await settle(response_ended.wait())
    logged_line(caplog.records, logging.WARNING, "record r-1")


@pytest.mark.parametrize("answer", [Response(b'{"detail":"gone"}', status_code=404), None], ids=["404", "none"])
async def test_a_late_answer_that_is_not_a_200_is_a_stall(limits, answer: Response | None) -> None:
    async def build(_key: str) -> Response | None:
        await asyncio.sleep(HEAD_S + 0.3)
        return answer

    async with served(build) as url:
        with pytest.raises(ApiCallTimedOut):
            await download(url)


@pytest.mark.parametrize("phase", ["head_wait", "padding", "quiet"])
async def test_the_build_stops_when_the_client_leaves(limits, response_ended, phase: str) -> None:
    if phase == "head_wait":
        limits.setattr(padded_stream, "HEAD_WAIT_S", 30.0)
    build = Build(0.5, RuntimeError("late")) if phase == "quiet" else Build(60)
    async with served(build) as url:
        port = int(url.rsplit(":", 1)[1].split("/")[0])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /s HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        await asyncio.wait_for(build.started.wait(), 2)
        if phase != "head_wait":
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            assert STREAM_PADDED_HEADER.lower().encode() in headers.lower()
        if phase == "quiet":
            await asyncio.wait_for(build.failed.wait(), 2)
            assert not await until(response_ended.is_set, timeout=0.5)  # held open although the build failed
        writer.close()
        await settle((response_ended if phase == "quiet" else build.cancelled).wait())


async def test_past_the_cap_a_download_is_not_padded(patient_limits) -> None:
    patient_limits.setattr(padded_stream, "MAX_PADDED_PER_CONNECTOR", 1)
    release = asyncio.Event()
    builds = {"first": Build(0, release=release), "second": Build(60)}

    async with served(lambda key: builds[key]()) as url:
        first = asyncio.create_task(download(f"{url}?key=first"))
        assert await until(lambda: padded_stream._padded["c-1"] == 1)
        with pytest.raises(ApiCallTimedOut):
            await download(f"{url}?key=second")
        release.set()
        assert (await first)["data"].strip() == BODY
        await settle(builds["second"].cancelled.wait())
    assert padded_stream._padded == {}


async def test_each_build_keeps_its_own_context(limits) -> None:
    who: ContextVar[str] = ContextVar("who")

    async def build(key: str) -> Response:
        await asyncio.sleep(HEAD_S + 0.3)
        return Response(f'{{"who": "{who.get()}"}}', media_type="application/octet-stream")

    def scoped(key: str) -> Coroutine[object, object, Response]:
        who.set(key)
        return build(key)

    async with served(scoped) as url:
        got = await asyncio.gather(*(download(f"{url}?key={k}") for k in ("org-a", "org-b")))
    assert [json.loads(g["data"])["who"] for g in got] == ["org-a", "org-b"]


async def test_the_header_lifts_the_overall_limit_only_for_a_spooled_download(limits) -> None:
    async def slow_body() -> Response:
        async def body() -> AsyncIterator[bytes]:
            for _ in range(5):
                await asyncio.sleep(0.4)
                yield b" "
            yield BODY

        return StreamingResponse(body(), headers={STREAM_PADDED_HEADER: "1"}, media_type="application/octet-stream")

    limits.setattr(padded_stream, "HEAD_WAIT_S", 30.0)
    async with served(lambda _key: slow_body()) as url:
        assert (await download(url))["data"].strip() == BODY
        with pytest.raises(ApiCallTimedOut):
            await make_api_call.retry_with(stop=stop_after_attempt(1), reraise=True)(url, "t")


@pytest.mark.parametrize("connectors", [["c-1"] * 8, ["c-a"] * 4 + ["c-b"] * 4], ids=["one", "two"])
async def test_each_connector_gets_two_padded_downloads_and_gives_them_back(patient_limits, connectors: list[str]) -> None:
    release = asyncio.Event()
    builds = {str(i): Build(0, release=release) for i in range(len(connectors))}
    refused = len(connectors) - 2 * len(set(connectors))
    async with served(lambda key: builds[key]()) as url:
        downloads = [asyncio.create_task(download(f"{url}?key={i}&cid={cid}")) for i, cid in enumerate(connectors)]
        assert await until(lambda: sum(task.done() for task in downloads) == refused, timeout=30)
        release.set()
        got = await asyncio.gather(*downloads, return_exceptions=True)
    padded = [cid for cid, answer in zip(connectors, got, strict=True) if isinstance(answer, dict)]
    assert sorted(padded) == sorted(list(set(connectors)) * 2)
    assert all(isinstance(answer, (dict, ApiCallTimedOut)) for answer in got)
    assert padded_stream._padded == {}


async def test_a_padded_download_that_fails_or_is_left_gives_its_place_back(limits) -> None:
    release = asyncio.Event()
    builds = {"raises": Build(0, ValueError("v"), release), "left": Build(60)}
    async with served(lambda key: builds[key]()) as url:
        raises, left = (asyncio.create_task(download(f"{url}?key={key}")) for key in builds)
        assert await until(lambda: padded_stream._padded == {"c-1": 2})
        release.set()
        left.cancel()
        await asyncio.gather(raises, left, return_exceptions=True)
        await settle(builds["left"].cancelled.wait())
    assert padded_stream._padded == {}


async def test_a_large_padded_body_goes_to_the_spool_whole(limits, spool) -> None:  # noqa: F811
    body = json.dumps({"blocks": [{"data": "x" * (6 * 1024 * 1024)}]}).encode()

    async def build(_key: str) -> Response:
        await asyncio.sleep(HEAD_S + 0.3)
        return Response(body, media_type="application/octet-stream")

    async with served(build) as url:
        data = (await download(url))["data"]
    try:
        assert data.read_bytes().lstrip(b" ") == body
    finally:
        data.release()
