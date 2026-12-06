"""``BlobStorage.read_binary_from_storage`` against the storage service's internal buffer route as it answers.

Main #4398 made the route send the raw bytes (``application/octet-stream``) instead of ``res.json(buffer)``.
The harness reads skill bundles and workspace objects through this method, so a reader that still parsed JSON
crashed every coding-engine task when it materialized its skills.
"""

from __future__ import annotations

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.modules.transformers.blob_storage import (
    BlobStorage,
    StoredObjectTooLarge,
    close_shared_session,
)

# Bytes that are not valid UTF-8, as the skill bundle object that failed was.
BYTES = bytes([0x50, 0x4B, 0x03, 0x04, 0xCB, 0xFF, 0x00, 0x80, 0x7F])


async def _read(answer: web.StreamResponse, monkeypatch: pytest.MonkeyPatch, **kwargs: int) -> bytes:
    async def buffer(request: web.Request) -> web.StreamResponse:
        return await answer(request) if callable(answer) else answer

    app = web.Application()
    app.router.add_get("/api/v1/document/internal/{documentId}/buffer", buffer)
    server = TestServer(app)
    await server.start_server()
    storage = object.__new__(BlobStorage)

    async def auth_and_config(_org_id: str) -> tuple[dict[str, str], str, str]:
        return {"Authorization": "Bearer t"}, str(server.make_url("")).rstrip("/"), "local"

    monkeypatch.setattr(storage, "_get_auth_and_config", auth_and_config)
    try:
        return await storage.read_binary_from_storage("org-1", "doc-1", **kwargs)
    finally:
        await close_shared_session()
        await server.close()


@pytest.mark.asyncio
async def test_the_raw_bytes_the_storage_service_sends_are_returned_as_they_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = web.Response(body=BYTES, content_type="application/octet-stream")
    assert await _read(answer, monkeypatch) == BYTES


@pytest.mark.asyncio
async def test_the_json_buffer_an_older_storage_service_sent_is_still_read(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = web.Response(text=json.dumps({"type": "Buffer", "data": list(BYTES)}), content_type="application/json")
    assert await _read(answer, monkeypatch) == BYTES


@pytest.mark.asyncio
async def test_a_json_answer_that_is_not_a_buffer_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = web.Response(text=json.dumps({"error": "nope"}), content_type="application/json")
    with pytest.raises(Exception, match="invalid binary object"):
        await _read(answer, monkeypatch)


@pytest.mark.asyncio
async def test_a_body_within_max_bytes_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = web.Response(body=BYTES, content_type="application/octet-stream")
    assert await _read(answer, monkeypatch, max_bytes=len(BYTES)) == BYTES


@pytest.mark.asyncio
async def test_a_body_over_max_bytes_is_refused_by_its_length(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = web.Response(body=BYTES, content_type="application/octet-stream")
    with pytest.raises(StoredObjectTooLarge):
        await _read(answer, monkeypatch, max_bytes=len(BYTES) - 1)


@pytest.mark.asyncio
async def test_a_chunked_body_is_refused_once_the_read_passes_max_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Content-Length: the read stops at the first chunk past the cap instead of taking the rest."""

    async def chunked(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        response.enable_chunked_encoding()
        await response.prepare(request)
        try:
            for _ in range(4):
                await response.write(bytes(1 << 20))
        except (ConnectionResetError, RuntimeError):
            pass
        return response

    with pytest.raises(StoredObjectTooLarge):
        await _read(chunked, monkeypatch, max_bytes=2 << 20)


@pytest.mark.asyncio
async def test_a_length_over_the_cap_is_refused_before_any_of_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer names a length over the cap and then sends nothing: the refusal must come from the length alone."""
    import asyncio

    sent = asyncio.Event()

    async def length_only(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/octet-stream", "Content-Length": str(64 << 20)})
        await response.prepare(request)
        await sent.wait()  # never sends the body while the reader waits
        return response

    try:
        with pytest.raises(StoredObjectTooLarge):
            # A hang backstop only: without the length check the read would wait for a body that never comes.
            await asyncio.wait_for(_read(length_only, monkeypatch, max_bytes=1 << 20), 20)
    finally:
        sent.set()
