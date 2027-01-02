"""The connector-stream download (path B) writes a large body to the spool as it arrives, as the signed-URL one does."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import aiohttp
import pytest
from aiohttp import web
from tenacity import stop_after_attempt

from app.utils import spool as sp
from app.utils.api_call import ResponseTooLargeError, make_api_call
from tests.support.settle import settle
from tests.unit.services.messaging.spool_support import MIB, serve, spool, spool_files  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def body_handler(
    total: int, *, cut_at: int | None = None, content_type: str = "application/octet-stream"
) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": content_type})
        response.content_length = total
        await response.prepare(request)
        sent = 0
        while sent < (cut_at if cut_at is not None else total):
            part = b"b" * min(MIB, (cut_at if cut_at is not None else total) - sent)
            await response.write(part)
            sent += len(part)
        if cut_at is not None:
            request.transport.close()
            return response
        await response.write_eof()
        return response

    return handler


async def test_a_large_stream_goes_to_the_spool_and_a_small_one_stays_bytes(serve, spool) -> None:  # noqa: F811
    serve.add("/big", body_handler(300 * 1024))
    serve.add("/small", body_handler(10 * 1024))
    base = await serve.up()
    big = await make_api_call(f"{base}/big", "t", spool_body=True)
    assert isinstance(big["data"], sp.SpoolHandle) and big["data"].read_bytes() == b"b" * (300 * 1024)
    small = await make_api_call(f"{base}/small", "t", spool_body=True)
    assert small["data"] == b"b" * (10 * 1024)
    big["data"].release()
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_without_the_flag_the_call_is_unchanged(serve, spool) -> None:  # noqa: F811
    serve.add("/big", body_handler(300 * 1024))
    base = await serve.up()
    got = await make_api_call(f"{base}/big", "t")
    assert got["data"] == b"b" * (300 * 1024) and spool_files(spool) == []


async def test_a_json_body_is_read_as_before(serve, spool) -> None:  # noqa: F811
    async def j(_r: web.Request) -> web.Response:
        return web.json_response({"a": 1})

    serve.add("/j", j)
    base = await serve.up()
    assert (await make_api_call(f"{base}/j", "t", spool_body=True)) == {"is_json": True, "data": {"a": 1}}


async def test_truncated_stream_removes_the_spool_file(serve, spool) -> None:  # noqa: F811
    """A body that ends short of its length: the partial file goes, and the error is the payload error the consumer
    classifies as transient (the record is delivered again)."""
    serve.add("/cut", body_handler(2 * MIB, cut_at=MIB + 100 * 1024))
    base = await serve.up()
    with pytest.raises(aiohttp.ClientPayloadError):
        await make_api_call(f"{base}/cut", "t", spool_body=True)
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_cap_is_checked_against_content_length_before_a_file_is_opened(serve, spool) -> None:  # noqa: F811
    serve.add("/big", body_handler(300 * 1024))
    base = await serve.up()
    with pytest.raises(ResponseTooLargeError):
        await make_api_call(f"{base}/big", "t", spool_body=True, max_bytes=100 * 1024)
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_a_413_from_the_connectors_service_is_a_size_refusal(serve, spool) -> None:  # noqa: F811
    async def refuse(_r: web.Request) -> web.Response:
        return web.Response(status=413, text="too large")

    serve.add("/r", refuse)
    base = await serve.up()
    with pytest.raises(ResponseTooLargeError):
        await make_api_call(f"{base}/r", "t", spool_body=True, max_bytes=1000)


async def test_enospc_on_the_stream_is_spool_full_and_not_retried(serve, spool, monkeypatch) -> None:  # noqa: F811
    import errno
    import os

    hits: list[int] = []
    inner = body_handler(2 * MIB)

    async def counted(request: web.Request) -> web.StreamResponse:
        hits.append(1)
        return await inner(request)

    serve.add("/big", counted)
    base = await serve.up()
    real = os.write
    calls = {"n": 0}

    def full(fd: int, data: bytes) -> int:
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError(errno.ENOSPC, "x")
        return real(fd, data)

    monkeypatch.setattr(sp.os, "write", full)
    with pytest.raises(sp.SpoolFull):
        await make_api_call(f"{base}/big", "t", spool_body=True)
    monkeypatch.undo()
    assert len(hits) == 1 and spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_a_compressed_body_is_not_taken_for_a_truncated_one(serve, spool) -> None:  # noqa: F811
    """With a Content-Encoding, Content-Length counts the encoded bytes and aiohttp hands over the decoded ones.
    Kills: comparing the decoded length with the header (the relay and the spooled read both failed)."""
    import gzip

    from app.utils.api_call import relay_stored_file

    payload = b"a" * 300_000
    packed = gzip.compress(payload)

    async def handler(_req: web.Request) -> web.Response:
        return web.Response(body=packed, headers={"Content-Encoding": "gzip", "Content-Type": "application/octet-stream"})

    serve.add("/f", handler)
    base = await serve.up()
    relayed = await relay_stored_file(base + "/f", "t", media_type="application/octet-stream")
    assert "Content-Length" not in relayed.headers or relayed.headers["Content-Length"] == str(len(payload))
    assert b"".join([chunk async for chunk in relayed.body_iterator]) == payload

    spooled = (await make_api_call(base + "/f", "t", spool_body=True))["data"]
    try:
        got = spooled.read_bytes() if isinstance(spooled, sp.SpoolHandle) else spooled
    finally:
        if isinstance(spooled, sp.SpoolHandle):
            spooled.release()
    assert got == payload


async def test_a_chunked_json_answer_is_held_to_the_cap(serve) -> None:  # noqa: F811
    """The legacy JSON shape is read whole; with no Content-Length only the read itself can enforce the cap."""
    import json

    from app.utils.api_call import relay_stored_file

    big = json.dumps({"data": list(b"q" * 2_000_000)}).encode()

    async def handler(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "application/json"})
        await resp.prepare(req)
        await resp.write(big)
        await resp.write_eof()
        return resp

    serve.add("/f", handler)
    base = await serve.up()
    with pytest.raises(ResponseTooLargeError):
        await relay_stored_file(base + "/f", "t", media_type="text/plain", max_bytes=100_000)


async def test_a_cancel_while_the_response_or_session_closes_releases_the_streamed_file(serve, spool, monkeypatch) -> None:  # noqa: F811
    """The body is complete when the contexts close. Kills: returning the handle from inside them (an exit that
    raised lost it, and its file and reservation stayed)."""
    import asyncio

    serve.add("/big", body_handler(300 * 1024))
    base = await serve.up()
    opened: list[sp.SpoolHandle] = []
    real_open = spool.open_handle
    monkeypatch.setattr(spool, "open_handle", lambda size: opened.append(real_open(size)) or opened[-1])
    for cls in (aiohttp.ClientResponse, aiohttp.ClientSession):
        real = cls.__aexit__

        async def exit_then_cancel(self, *args, real=real) -> None:
            await real(self, *args)
            raise asyncio.CancelledError

        before = len(opened)
        # A context per case: undo() would also drop the spool fixture's patches (its 64 KiB threshold among them).
        with monkeypatch.context() as patched:
            patched.setattr(cls, "__aexit__", exit_then_cancel)
            with pytest.raises(asyncio.CancelledError):
                await make_api_call(f"{base}/big", "t", spool_body=True)
        assert len(opened) == before + 1, cls       # the body did go to a spool file in this case
        assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_a_relay_whose_client_leaves_before_the_body_starts_closes_the_upstream(serve, monkeypatch) -> None:  # noqa: F811
    """The server sends the headers, then iterates the body: a client that is gone by then never starts it, so only
    the response itself can close the upstream. Kills: closing only in the body generator's finally."""
    from app.utils.api_call import relay_stored_file

    serve.add("/f", body_handler(3 * MIB))
    base = await serve.up()
    closed: list[str] = []
    for cls, name in ((aiohttp.ClientResponse, "close"), (aiohttp.ClientSession, "close")):
        real = getattr(cls, name)

        def spy(self, *a, real=real, label=cls.__name__, **k) -> object:
            closed.append(label)
            return real(self, *a, **k)

        monkeypatch.setattr(cls, name, spy)

    relayed = await relay_stored_file(base + "/f", "t", media_type="application/octet-stream")

    async def receive() -> dict:
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            raise OSError("client gone")

    with pytest.raises((OSError, BaseExceptionGroup)):
        await relayed({"type": "http"}, receive, send)
    assert closed.count("ClientResponse") >= 1 and closed.count("ClientSession") == 1


JSON_FILE = b'{\n  "zeta": 1,\n  // a comment\n  "alpha": [\n    1,\n    2\n  ]\n}\n'


@pytest.mark.parametrize("spool_body", [True, False])
@pytest.mark.parametrize("max_bytes", [None, 10 * MIB])
async def test_a_raw_body_is_the_files_own_bytes_even_when_served_as_json(serve, spool, spool_body, max_bytes) -> None:  # noqa: F811
    """A repository's `.json` is indexed as its lines: decoding it would give one re-ordered line."""
    async def j(_r: web.Request) -> web.Response:
        return web.Response(body=JSON_FILE, content_type="application/json")

    serve.add("/j", j)
    base = await serve.up()
    got = await make_api_call(f"{base}/j", "t", spool_body=spool_body, max_bytes=max_bytes, raw_body=True)
    assert got == {"is_json": False, "data": JSON_FILE}
    assert spool_files(spool) == []


async def test_a_raw_body_of_json_is_never_decoded_whatever_it_holds(serve, spool) -> None:  # noqa: F811
    body = b'{"b": 2, "a": 1}\n'

    async def j(_r: web.Request) -> web.Response:
        return web.Response(body=body, content_type="application/json")

    serve.add("/j", j)
    base = await serve.up()
    assert (await make_api_call(f"{base}/j", "t", raw_body=True))["data"] == body
    assert (await make_api_call(f"{base}/j", "t"))["data"] == {"b": 2, "a": 1}, "the default is unchanged"


async def test_a_slow_downstream_consumer_is_not_cut_by_a_total_timeout(serve, monkeypatch) -> None:  # noqa: F811
    """Starlette waits for each send, so a slow client paces the whole body. The upstream is healthy: no total limit
    may end the relay. A 0.4 s total stands in for the default 300 s; the consumer takes longer than it.
    Kills: a session with the default timeout (its total includes the body)."""
    import asyncio

    from app.utils.api_call import relay_stored_file

    monkeypatch.setattr(aiohttp.client, "DEFAULT_TIMEOUT", aiohttp.ClientTimeout(total=0.4))
    serve.add("/f", body_handler(4 * MIB))
    base = await serve.up()
    relayed = await relay_stored_file(base + "/f", "t", media_type="application/octet-stream")
    got = 0
    async for chunk in relayed.body_iterator:
        got += len(chunk)
        await asyncio.sleep(0.25)  # under the read limit, 4 chunks: 1 s in all
    assert got == 4 * MIB


async def test_an_upstream_that_stalls_past_the_read_limit_fails_the_relay(serve, monkeypatch) -> None:  # noqa: F811
    """Kills: no read limit at all (a stalled storage service would hold the relay for ever)."""
    import asyncio

    from app.utils import api_call
    from app.utils.api_call import relay_stored_file

    monkeypatch.setattr(api_call, "_RELAY_SOCK_READ_S", 0.3)

    release = asyncio.Event()

    async def stalls(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        response.content_length = 2 * MIB
        await response.prepare(request)
        await response.write(b"s" * MIB)
        await release.wait()  # held until the test is done: only a read limit can end the relay before that
        return response

    serve.add("/f", stalls)
    base = await serve.up()
    relayed = await relay_stored_file(base + "/f", "t", media_type="application/octet-stream")
    try:
        with pytest.raises(aiohttp.SocketTimeoutError):
            async with asyncio.timeout(10):  # a missing read limit shows as this deadline, not as the error
                async for _ in relayed.body_iterator:
                    pass
    finally:
        release.set()


async def test_the_relay_bounds_its_connection_phase_but_not_the_body(monkeypatch) -> None:
    """With no total, only ``connect`` bounds name resolution and the wait for a connection. Kills: leaving it unset."""
    from app.utils import api_call

    seen: list[aiohttp.ClientTimeout] = []

    class Stop(Exception):
        pass

    class Session:
        def __init__(self, *a, timeout: aiohttp.ClientTimeout, **k) -> None:
            seen.append(timeout)

        async def get(self, *a, **k):  # noqa: ANN202
            raise Stop

        async def close(self) -> None:
            return None

    monkeypatch.setattr(api_call.aiohttp, "ClientSession", Session)
    with pytest.raises(Stop):
        await api_call.relay_stored_file("http://storage/f", "t", media_type="application/octet-stream")
    # Exact values: aiohttp reads 0 (and None) as "no limit", so a truthiness check would pass an unbounded wait.
    assert seen and seen[0].total is None
    assert (seen[0].connect, seen[0].sock_connect, seen[0].sock_read) == (
        api_call._RELAY_CONNECT_S, api_call._RELAY_SOCK_CONNECT_S, api_call._RELAY_SOCK_READ_S,
    )
    assert min(seen[0].connect, seen[0].sock_connect, seen[0].sock_read) > 0


@pytest.mark.parametrize("status", [500, 200])
async def test_a_buffered_answer_that_drips_is_cut_at_its_overall_limit(serve, monkeypatch, status) -> None:  # noqa: F811
    """An error body (non-2xx) and the legacy JSON answer are read whole; a chunk now and then resets the read stall,
    so only an overall limit ends them. The proof is an order, not a duration: the client leaves (and the server sees
    it) while the drip still has most of its chunks to send. Kills: reading them with no overall limit (the drip then
    runs to its end before the call returns)."""
    from app.utils import api_call
    from tests.support.settle import settle

    monkeypatch.setattr(api_call, "_RELAY_BUFFERED_READ_S", 0.3)
    chunks, sent = 100, {"n": 0}
    server_done = asyncio.Event()

    async def drip(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=status, headers={"Content-Type": "application/json"})
        await resp.prepare(req)
        try:
            for _ in range(chunks):
                await resp.write(b" ")
                sent["n"] += 1
                await asyncio.sleep(0.05)
            await resp.write_eof()
        except (ConnectionResetError, ConnectionError):
            pass  # the client left: what this test waits for
        finally:
            server_done.set()
        return resp

    serve.add("/f", drip)
    base = await serve.up()
    with pytest.raises(TimeoutError):
        await api_call.relay_stored_file(base + "/f", "t", media_type="application/octet-stream")
    assert sent["n"] < chunks              # the call returned while the drip was still sending
    await settle(server_done.wait())       # a hang guard only: the server sees the client gone
    assert sent["n"] < chunks              # and it never got to send them all


# The limits, against a real server: a connector that never answers is cut at the read limit after one attempt (in
# production the 300 s overall limit took 911 s over three attempts, the stall being before the response headers), and
# a file that keeps arriving is never cut by an overall limit, however long it takes.


async def test_a_connector_that_never_answers_is_cut_at_the_read_limit_after_one_attempt(serve, spool, monkeypatch) -> None:  # noqa: F811
    from app.utils import api_call
    from app.utils.api_call import ApiCallTimedOut

    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", 0.3)
    hits = 0
    release = asyncio.Event()

    async def silent(_r: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        await release.wait()  # no headers, as the connector stream in production
        return web.Response(body=b"late")

    serve.add("/silent", silent)
    base = await serve.up()
    try:
        with pytest.raises(ApiCallTimedOut):
            await make_api_call(f"{base}/silent", "t", spool_body=True)
    finally:
        release.set()
    assert hits == 1, "cut at the read limit, with no retries seconds apart"
    assert spool_files(spool) == []


async def test_an_answer_that_starts_late_is_read_when_the_caller_allows_the_wait(serve, spool, monkeypatch) -> None:  # noqa: F811
    """A connector that prepares the whole page first: the headers come after both the read limit and the overall one."""
    from app.utils import api_call
    from tests.support.eventually import until

    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", 1.0)
    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", 1.0)
    hits = 0

    async def late(_r: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        loop = asyncio.get_running_loop()
        both_limits_passed = loop.time() + 1.5
        await until(lambda: loop.time() >= both_limits_passed)
        return web.Response(body=b"the page", content_type="application/octet-stream")

    serve.add("/late", late)
    base = await serve.up()
    got = await make_api_call(f"{base}/late", "t", spool_body=True, first_answer_s=lambda: 60.0)
    assert got == {"is_json": False, "data": b"the page"}
    assert hits == 1


@pytest.mark.parametrize(("status", "content_type"), [(200, "application/json"), (502, "text/plain")])
async def test_a_json_or_error_body_that_stops_is_cut_at_the_read_limit_not_the_first_answer_one(
    serve, spool, monkeypatch, status: int, content_type: str,  # noqa: F811
) -> None:
    from app.utils import api_call
    from app.utils.api_call import ApiCallTimedOut

    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", 0.3)
    release = asyncio.Event()

    async def stops(r: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(status=status, headers={"Content-Type": content_type})
        await response.prepare(r)
        await response.write(b'{"a": ')
        await release.wait()
        return response

    serve.add("/stops", stops)
    base = await serve.up()
    try:
        async with asyncio.timeout(20):
            with pytest.raises(ApiCallTimedOut):
                await make_api_call(f"{base}/stops", "t", spool_body=True, first_answer_s=lambda: 60.0)
    finally:
        release.set()


async def test_a_short_wait_for_the_headers_does_not_shorten_the_bodys_limit(serve, spool, monkeypatch) -> None:  # noqa: F811
    from tests.support.eventually import until

    async def pauses(r: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        await response.prepare(r)
        await response.write(b"one ")
        loop = asyncio.get_running_loop()
        header_wait_passed = loop.time() + 1.5
        await until(lambda: loop.time() >= header_wait_passed)
        await response.write(b"two")
        return response

    serve.add("/pauses", pauses)
    base = await serve.up()
    got = await make_api_call(f"{base}/pauses", "t", spool_body=True, first_answer_s=lambda: 1.0)
    assert got == {"is_json": False, "data": b"one two"}


async def test_each_attempt_asks_how_long_it_may_wait_for_the_headers(serve, spool, monkeypatch) -> None:  # noqa: F811
    from tenacity import wait_none

    monkeypatch.setattr(make_api_call.retry, "wait", wait_none())
    asked: list[float] = []

    async def fails(_r: web.Request) -> web.Response:
        return web.Response(status=502, text="bad gateway")

    def left() -> float:
        asked.append(60.0)
        return 60.0

    serve.add("/fails", fails)
    base = await serve.up()
    with pytest.raises(Exception):  # noqa: B017 - the last 502, wrapped by the retry
        await make_api_call(f"{base}/fails", "t", spool_body=True, first_answer_s=left)
    assert len(asked) > 1


async def test_an_answer_that_never_starts_is_cut_at_the_first_answer_limit(serve, spool, monkeypatch) -> None:  # noqa: F811
    from app.utils.api_call import ApiCallTimedOut

    release = asyncio.Event()

    async def silent(_r: web.Request) -> web.Response:
        await release.wait()
        return web.Response(body=b"late")

    serve.add("/silent", silent)
    base = await serve.up()
    try:
        with pytest.raises(ApiCallTimedOut) as raised:
            await settle(make_api_call(f"{base}/silent", "t", spool_body=True, first_answer_s=lambda: 0.3))
    finally:
        release.set()
    assert raised.value.retryable is False


@pytest.mark.parametrize("sent", [1024, 320 * 1024], ids=["in-memory", "in-the-spool-file"])
async def test_a_body_that_stalls_is_cut_at_the_read_limit_whatever_the_first_answer_was_allowed(
    serve, spool, monkeypatch, sent: int,  # noqa: F811
) -> None:
    from app.utils import api_call
    from app.utils.api_call import ApiCallTimedOut

    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", 0.3)
    release = asyncio.Event()

    async def stalls(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        await response.prepare(request)
        await response.write(b"s" * sent)
        await release.wait()
        return response

    serve.add("/stalls", stalls)
    base = await serve.up()
    try:
        with pytest.raises(ApiCallTimedOut):
            await settle(make_api_call(f"{base}/stalls", "t", spool_body=True, first_answer_s=lambda: 600.0))
    finally:
        release.set()
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_a_file_that_keeps_arriving_finishes_past_the_overall_limit(serve, spool, monkeypatch) -> None:  # noqa: F811
    from app.utils import api_call

    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", 0.5)
    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", 0.3)  # only a body read into memory has one
    chunks, size = 8, 40 * 1024

    async def trickle(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        response.content_length = chunks * size
        await response.prepare(request)
        for _ in range(chunks):
            await asyncio.sleep(0.1)  # each gap under the read limit; together past the overall one
            await response.write(b"t" * size)
        await response.write_eof()
        return response

    serve.add("/trickle", trickle)
    base = await serve.up()
    got = await make_api_call(f"{base}/trickle", "t", spool_body=True)
    data = got["data"]
    assert isinstance(data, sp.SpoolHandle), "past the spool threshold: written to the file"
    try:
        assert data.read_bytes() == b"t" * (chunks * size)
    finally:
        data.release()


async def test_a_body_read_into_memory_keeps_its_overall_limit(serve, spool, monkeypatch) -> None:  # noqa: F811
    from app.utils import api_call
    from app.utils.api_call import ApiCallTimedOut

    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", 0.3)

    async def trickle(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        await response.prepare(request)
        for _ in range(8):
            await asyncio.sleep(0.1)
            await response.write(b"t" * 1024)
        await response.write_eof()
        return response

    serve.add("/trickle", trickle)
    base = await serve.up()
    once = make_api_call.retry_with(stop=stop_after_attempt(1), reraise=True)  # a timeout here keeps its retries
    with pytest.raises(ApiCallTimedOut):
        await once(f"{base}/trickle", "t")


def _trickled(content_type: str = "application/octet-stream", *, status: int = 200, size: int = 1024):  # noqa: ANN202
    async def trickle(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(status=status, headers={"Content-Type": content_type})
        await response.prepare(request)
        for _ in range(8):
            await asyncio.sleep(0.1)  # each gap under the read limit; together past the overall one
            await response.write(b"t" * size)
        await response.write_eof()
        return response

    return trickle


# A download to the spool has no overall limit on the session, so whatever it reads into memory is held to the overall
# limit by the call itself: a small body, a JSON body, an error body, and a large body the spool could not take.
@pytest.mark.parametrize(
    ("content_type", "status"),
    [("application/octet-stream", 200), ("application/json", 200), ("text/plain", 500)],
    ids=["small-body", "json-body", "error-body"],
)
async def test_a_spooled_download_keeps_the_overall_limit_on_what_it_reads_into_memory(
    serve, spool, monkeypatch, content_type: str, status: int,  # noqa: F811
) -> None:
    from app.utils import api_call
    from app.utils.api_call import ApiCallTimedOut

    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", 0.3)
    serve.add("/trickle", _trickled(content_type, status=status))
    base = await serve.up()
    with pytest.raises(ApiCallTimedOut) as raised:
        await make_api_call(f"{base}/trickle", "t", spool_body=True)
    assert raised.value.retryable is False
    assert spool_files(spool) == []


async def test_a_large_body_the_spool_could_not_take_keeps_the_overall_limit(serve, spool, monkeypatch) -> None:  # noqa: F811
    from app.utils import api_call
    from app.utils.api_call import ApiCallTimedOut

    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", 0.3)
    monkeypatch.setattr(sp, "get_record_spool", lambda: None)  # the memory fallback
    serve.add("/trickle", _trickled(size=40 * 1024))  # 320 KiB, past the 64 KiB threshold
    base = await serve.up()
    with pytest.raises(ApiCallTimedOut):
        await make_api_call(f"{base}/trickle", "t", spool_body=True)


async def test_a_body_in_memory_is_cut_while_it_waits_for_its_end(serve, spool, monkeypatch) -> None:  # noqa: F811
    """Every gap under the read limit, and the last bytes in before the overall limit: the wait for the end is held to
    it too, so a body held in memory never comes back past it."""
    from app.utils import api_call
    from app.utils.api_call import ApiCallTimedOut

    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", 600.0)  # the read limit never ends this wait
    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", 0.3)
    release = asyncio.Event()

    async def late_end(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        await response.prepare(request)
        await response.write(b"t" * 1024)
        await release.wait()  # the end comes only after the overall limit
        await response.write_eof()
        return response

    serve.add("/late-end", late_end)
    base = await serve.up()
    try:
        with pytest.raises(ApiCallTimedOut):
            await settle(make_api_call(f"{base}/late-end", "t", spool_body=True))
        assert not release.is_set(), "cut while the end was still to come"
    finally:
        release.set()
    assert spool_files(spool) == []


async def test_a_body_in_memory_is_held_to_the_overall_limit_after_its_last_write(serve, spool, monkeypatch) -> None:  # noqa: F811
    """The whole body already received, and its last write (where a spool that could not be opened falls back to
    memory) ends past the overall limit: reading the end then never waits, so the check after the write cuts it.
    The write is let finish only once the loop's clock has passed the deadline, and the test checks it did finish, so
    a deadline that expired before the write (the check before it) cannot pass for this one."""
    from app.utils import api_call
    from app.utils.api_call import ApiCallTimedOut
    from tests.support.eventually import until

    held: dict[str, float] = {}
    read_spooled = api_call._read_spooled

    async def with_a_deadline_ahead(*args, deadline=None, **kwargs):  # noqa: ANN202
        held["deadline"] = asyncio.get_running_loop().time() + 1.0  # the body is local and arrives at once: within it
        return await read_spooled(*args, deadline=held["deadline"], **kwargs)

    written = asyncio.Event()
    write = sp.BodySink.write

    async def write_then_pass_the_deadline(self: sp.BodySink, chunk: bytes) -> None:
        await write(self, chunk)
        written.set()
        loop = asyncio.get_running_loop()
        assert await until(lambda: loop.time() > held["deadline"], timeout=60.0)

    monkeypatch.setattr(api_call, "_read_spooled", with_a_deadline_ahead)
    monkeypatch.setattr(sp.BodySink, "write", write_then_pass_the_deadline)
    serve.add("/small", body_handler(10 * 1024))
    base = await serve.up()
    with pytest.raises(ApiCallTimedOut) as raised:
        await make_api_call(f"{base}/small", "t", spool_body=True)
    assert written.is_set(), "cut after the write, not before it"
    assert raised.value.retryable is False
    assert spool_files(spool) == []
