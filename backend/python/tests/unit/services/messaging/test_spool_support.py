"""The shared spool test helpers do what the tests that use them assume."""
from __future__ import annotations

from typing import TYPE_CHECKING

import aiohttp

from tests.unit.services.messaging.record_spool_support import BODY, build
from tests.unit.services.messaging.spool_support import (  # noqa: F401
    MIB,
    serve,
    sized_handler,
    spool,
    spool_files,
)

if TYPE_CHECKING:
    from app.utils import spool as sp


async def test_sized_handler_streams_exactly_its_size_with_or_without_a_length(serve) -> None:  # noqa: F811
    hits: list[int] = []
    serve.add("/sized", sized_handler(MIB + 7, hits=hits))
    serve.add("/unsized", sized_handler(10, content_length=False))
    base = await serve.up()
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{base}/sized") as response:
            assert response.content_length == MIB + 7
            assert await response.read() == b"x" * (MIB + 7)
        async with session.get(f"{base}/unsized") as response:
            assert response.content_length is None
            assert await response.read() == b"x" * 10
    assert hits == [1]


async def test_build_downloads_body_into_a_spool_handle(spool) -> None:  # noqa: F811
    async def on_event(_data: dict, spool_handle: sp.SpoolHandle | None = None):  # noqa: ANN202
        if False:
            yield

    handler, payload, handles, patches = build(spool, on_event)
    assert payload["recordId"] == "r1" and handles == []
    with patches[0]:
        handle = await handler._download_from_signed_url(signed_url=payload["signedUrl"], record_id="r1", doc={})
    assert handles == [handle] and handle.read_bytes() == BODY
    handle.release()
    assert spool_files(spool) == []
