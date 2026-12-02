"""SEC-FS-04 (C6.37): the connector service serves an artifact or upload of an
active type (HTML, SVG, XML, script) as a sandboxed attachment, and every type
with nosniff, so no proxy of it shows one as a page."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.responses import Response

from app.utils.untrusted_content import (
    UNTRUSTED_CONTENT_CSP,
    is_active_content_type,
    untrusted_content_headers,
)

_ROUTER = "app.connectors.api.router"


@pytest.mark.parametrize(
    "content_type",
    ["text/html", "text/html; charset=utf-8", "image/svg+xml", "application/xhtml+xml", "text/xml",
     "application/xml", "application/atom+xml", "text/javascript", "application/javascript", "TEXT/HTML"],
)
def test_sec_fs_04_active_types_are_sandboxed_attachments(content_type: str) -> None:
    assert is_active_content_type(content_type)
    assert untrusted_content_headers(content_type) == {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": UNTRUSTED_CONTENT_CSP,
        "Content-Disposition": "attachment",
    }


@pytest.mark.parametrize("content_type", ["image/png", "application/pdf", "text/plain", "text/csv", None, ""])
def test_sec_fs_04_passive_types_keep_their_preview_with_nosniff(content_type: str | None) -> None:
    assert not is_active_content_type(content_type)
    assert untrusted_content_headers(content_type) == {"X-Content-Type-Options": "nosniff"}


async def _relay(_route: str, _token: str, *, media_type: str, headers: dict | None = None, max_bytes: int | None = None) -> Response:
    """The storage relay as the router calls it: the headers it is given are the ones the answer carries."""
    return Response(content=b"<svg onload=x()>", media_type=media_type, headers=dict(headers or {}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mime", "attachment"),
    [("text/html", True), ("image/svg+xml", True), ("image/png", False)],
)
async def test_sec_fs_04_artifact_stream_carries_the_headers(mime: str, attachment: bool) -> None:
    from app.connectors.api.router import _stream_artifact_from_storage

    record = MagicMock()
    record.external_record_id = "ext-1"
    record.mime_type = mime
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"storage": {"endpoint": "http://store"}})
    with patch(f"{_ROUTER}.generate_jwt", new_callable=AsyncMock, return_value="tok"), \
         patch(f"{_ROUTER}.relay_stored_file", new=_relay):
        response = await _stream_artifact_from_storage(record, "o1", config)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert (response.headers.get("content-disposition") == "attachment") is attachment
    assert (response.headers.get("content-security-policy") == UNTRUSTED_CONTENT_CSP) is attachment


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["stream", "json"])
async def test_sec_fs_04_the_real_relay_puts_the_headers_on_what_it_returns(answer: str, unused_tcp_port: int) -> None:
    """Through the real ``relay_stored_file`` and a loopback storage service (the router-level test above replaces
    it): the headers the router hands over are on the streaming answer and on the legacy JSON one.
    Kills: a relay that builds either response without them."""
    from aiohttp import web

    from app.connectors.api.router import _stream_artifact_from_storage

    async def handler(request: web.Request) -> web.StreamResponse:
        if answer == "json":
            return web.json_response({"data": list(b"<svg onload=x()>")})
        return web.Response(body=b"<svg onload=x()>", content_type="application/octet-stream")

    app = web.Application()
    app.router.add_get("/api/v1/document/internal/ext-1/buffer", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
    try:
        record = MagicMock()
        record.external_record_id = "ext-1"
        record.mime_type = "image/svg+xml"
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"storage": {"endpoint": f"http://127.0.0.1:{unused_tcp_port}"}})
        with patch(f"{_ROUTER}.generate_jwt", new_callable=AsyncMock, return_value="tok"):
            response = await _stream_artifact_from_storage(record, "o1", config)
        if answer == "stream":
            assert [c async for c in response.body_iterator] == [b"<svg onload=x()>"]
        else:
            assert type(response).__name__ == "Response" and response.body == b"<svg onload=x()>"
    finally:
        await runner.cleanup()
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"] == "attachment"
    assert response.headers["content-security-policy"] == UNTRUSTED_CONTENT_CSP
