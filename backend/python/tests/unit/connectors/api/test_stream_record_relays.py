"""The connectors service relays a stored file in chunks, never whole: a capped type is refused on Content-Length
first, and a relay cut short ends the response short so the indexer retries the download."""
from __future__ import annotations

import tracemalloc
from typing import TYPE_CHECKING

import aiohttp
import pytest
from aiohttp import web
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.connectors.api import router as router_module
from app.utils.api_call import ApiCallError, ResponseTooLargeError, relay_stored_file
from tests.unit.services.messaging.spool_support import MIB, serve  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

CHUNK = b"s" * MIB


def storage(
    total: int, *, cut_at: int | None = None, status: int = 200, content_type: str = "application/octet-stream"
) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
    async def handler(request: web.Request) -> web.StreamResponse:
        if status != 200:
            return web.Response(status=status, text="no")
        response = web.StreamResponse(headers={"Content-Type": content_type})
        response.content_length = total
        await response.prepare(request)
        limit = total if cut_at is None else cut_at
        sent = 0
        while sent < limit:
            part = CHUNK[: min(MIB, limit - sent)]
            await response.write(part)
            sent += len(part)
        if cut_at is not None:
            request.transport.close()
            return response
        await response.write_eof()
        return response

    return handler


async def drain(response: StreamingResponse) -> tuple[int, int]:
    total = biggest = 0
    async for chunk in response.body_iterator:
        total += len(chunk)
        biggest = max(biggest, len(chunk))
    return total, biggest


async def test_a_large_response_is_relayed_in_chunks(serve) -> None:  # noqa: F811
    serve.add("/f", storage(64 * MIB))
    base = await serve.up()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        response = await relay_stored_file(f"{base}/f", "t", media_type="application/pdf", headers={"X-A": "1"})
        assert isinstance(response, StreamingResponse)
        assert response.headers["content-length"] == str(64 * MIB) and response.headers["x-a"] == "1"
        total, biggest = await drain(response)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert total == 64 * MIB and biggest <= MIB
    assert peak < 16 * MIB, peak  # main: the whole 64 MiB, twice


async def test_a_capped_type_is_refused_on_content_length_before_relaying(serve) -> None:  # noqa: F811
    serve.add("/f", storage(5 * MIB))
    base = await serve.up()
    with pytest.raises(ResponseTooLargeError):
        await relay_stored_file(f"{base}/f", "t", media_type="text/plain", max_bytes=MIB)


async def test_truncated_relay_retries(serve) -> None:  # noqa: F811
    """Headers are out, so the status cannot change: the stream raises, the response ends short of its length, and
    the indexer's client sees a payload error (transient: the delivery is retried)."""
    serve.add("/cut", storage(4 * MIB, cut_at=MIB + 5))
    base = await serve.up()
    response = await relay_stored_file(f"{base}/cut", "t", media_type="application/pdf")
    with pytest.raises(aiohttp.ClientPayloadError):
        await drain(response)


async def test_a_cap_crossed_with_no_length_cuts_the_relay(serve) -> None:  # noqa: F811
    async def chunked(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        for _ in range(4):
            await response.write(CHUNK)
        await response.write_eof()
        return response

    serve.add("/c", chunked)
    base = await serve.up()
    response = await relay_stored_file(f"{base}/c", "t", media_type="text/plain", max_bytes=2 * MIB)
    with pytest.raises(ResponseTooLargeError):
        await drain(response)


async def test_a_storage_error_status_is_an_api_call_error(serve) -> None:  # noqa: F811
    serve.add("/f", storage(1, status=404))
    base = await serve.up()
    with pytest.raises(ApiCallError) as raised:
        await relay_stored_file(f"{base}/f", "t", media_type="text/plain")
    assert raised.value.status_code == 404


async def test_a_legacy_json_answer_is_still_read_whole(serve) -> None:  # noqa: F811
    async def legacy(_r: web.Request) -> web.Response:
        return web.json_response({"data": [104, 105]})

    serve.add("/l", legacy)
    base = await serve.up()
    response = await relay_stored_file(f"{base}/l", "t", media_type="text/plain")
    assert response.body == b"hi"


def test_the_cap_applies_to_log_and_cfg_only() -> None:
    from types import SimpleNamespace

    from app.config import file_types

    assert router_module._relay_cap(SimpleNamespace(record_name="a.log")) == file_types.TEXT_LOG_HARD_LIMIT_BYTES
    assert router_module._relay_cap(SimpleNamespace(record_name="a.cfg")) == file_types.TEXT_LOG_HARD_LIMIT_BYTES
    assert router_module._relay_cap(SimpleNamespace(record_name="a.pdf")) is None
    assert router_module._relay_cap(SimpleNamespace(record_name=None)) is None


def test_a_refused_size_answers_413_and_other_failures_keep_their_mapping() -> None:
    refused = router_module._relay_failure(ResponseTooLargeError(10))
    assert isinstance(refused, HTTPException) and refused.status_code == 413
    assert router_module._relay_failure(ApiCallError("x", status_code=404)).status_code == 404
