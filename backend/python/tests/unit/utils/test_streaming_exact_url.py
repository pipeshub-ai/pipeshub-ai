"""stream_content requests a presigned URL exactly as generated, dot segments included."""

from collections.abc import AsyncIterator
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from fastapi import HTTPException

from app.utils.streaming import _url_to_request, stream_content


@pytest.fixture
async def server() -> AsyncIterator[tuple[str, list[str]]]:
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request.raw_path)
        return web.Response(body=b"object bytes")

    app = web.Application()
    app.router.add_route("GET", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", seen
    finally:
        await runner.cleanup()


def _plain_session(**kwargs: object) -> aiohttp.ClientSession:
    kwargs.pop("allow_private", None)
    kwargs.pop("operator_hosts", None)
    kwargs.pop("operator_proxy", None)
    return aiohttp.ClientSession(**kwargs)


async def _read(url: str) -> bytes:
    with patch("app.connectors.sources.web.address_guard.create_guarded_session", _plain_session):
        return b"".join([chunk async for chunk in stream_content(url, record_id="r1")])


@pytest.mark.parametrize(
    "path",
    [
        "/bucket/dots/./same-dir.txt",
        "/bucket/dots/../up-one.txt",
        "/bucket/specials/percent%2Fnot-a-slash.txt",
    ],
)
async def test_presigned_url_path_reaches_the_server_unchanged(
    server: tuple[str, list[str]], path: str
) -> None:
    base, seen = server
    query = "?X-Amz-Signature=ab%2Fcd&X-Amz-Expires=60"
    assert await _read(f"{base}{path}{query}") == b"object bytes"
    assert seen == [f"{path}{query}"]


async def test_url_with_characters_to_quote_is_still_quoted(server: tuple[str, list[str]]) -> None:
    base, seen = server
    assert await _read(f"{base}/bucket/a file é.txt") == b"object bytes"
    assert seen == ["/bucket/a%20file%20%C3%A9.txt"]


@pytest.mark.parametrize(
    ("url", "exact"),
    [
        ("https://h/a/./b?sig=a%2Fb", True),
        ("https://h/a b", False),
        ("https://h/100%.txt", False),
        ("https://h/caf%C3%A9", True),
        ("http://[::1]:9000/a/./b", True),
        ("https://h/a[1].txt?x=[2]", False),
        ("https://h/a[1].txt", False),
        ("https://h/a?x=[2]", False),
        ("https://user@[::1]/a[1]", False),
        ("https://h:bad/a", False),
        ("http://[::1/a", False),
    ],
)
def test_only_percent_encoded_urls_are_sent_as_given(url: str, exact: bool) -> None:
    assert (_url_to_request(url) is not url) is exact


@pytest.mark.parametrize("url", ["https://example.com:bad/a", "http://[::1/a"])
async def test_a_url_yarl_rejects_is_still_a_bad_gateway(url: str) -> None:
    with pytest.raises(HTTPException) as raised:
        await _read(url)
    assert raised.value.status_code == 502
