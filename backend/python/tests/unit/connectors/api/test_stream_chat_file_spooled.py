"""A large chat file goes to disk while it is read, is compared there, and is handed on from there."""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from fastapi import HTTPException
from fastapi.responses import Response
from starlette.requests import ClientDisconnect

from app.config.constants.arangodb import MimeTypes
from app.connectors.api import router
from app.models.entities import RecordType
from app.utils import spool as sp
from tests.unit.services.messaging.spool_support import (  # noqa: F401
    serve,
    sized_handler,
    spool,
    spool_files,
)

if TYPE_CHECKING:
    from starlette.responses import Response as StarletteResponse

SIZE = 300 * 1024
GOOD = hashlib.sha256(b"x" * SIZE).hexdigest()


async def _open(serve: Any, content_hash: str, handler: Any = None, **kwargs: Any) -> StarletteResponse:  # noqa: ANN401, F811
    serve.add("/api/v1/document/internal/doc-1/buffer", handler or sized_handler(SIZE))
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"storage": {"endpoint": await serve.up()}})
    record = MagicMock(
        id="rec-1", external_record_id="doc-1", mime_type="image/png", record_type=RecordType.ARTIFACT, record_name="a.png",
        version=2, versions=[
            {"registryVersion": 1, "storageVersion": 0, "contentHash": "of-the-first"},
            {"registryVersion": 2, "storageVersion": 1, "contentHash": content_hash},
        ],
    )
    with patch.object(router, "generate_jwt", AsyncMock(return_value="t")):
        return await router._stream_artifact_from_storage(record, "org-1", config, version=2, **kwargs)


def _nothing_left(spool: sp.RecordSpool) -> bool:  # noqa: F811
    return spool_files(spool) == [] and spool.reserved_bytes == 0


async def _send(response: StarletteResponse, send: Any) -> None:  # noqa: ANN401
    async def receive() -> dict:
        return {"type": "http.request"}

    await response({"type": "http", "asgi": {"spec_version": "2.4"}, "method": "GET", "headers": []}, receive, send)


async def test_a_large_file_is_given_from_disk_and_removed(serve, spool) -> None:  # noqa: F811
    response = await _open(serve, GOOD)
    assert len(spool_files(spool)) == 1
    assert (response.headers["content-length"], response.headers["content-type"]) == (str(SIZE), "image/png")
    assert response.headers["x-content-type-options"] == "nosniff"
    sent: list[bytes] = []

    async def send(message: dict) -> None:
        sent.append(message.get("body", b""))

    await _send(response, send)
    assert b"".join(sent) == b"x" * SIZE
    assert _nothing_left(spool)


async def test_a_large_file_with_other_content_is_not_found(serve, spool) -> None:  # noqa: F811
    with pytest.raises(HTTPException) as refused:
        _ = await _open(serve, "of-another-upload")
    assert refused.value.status_code == 404
    assert _nothing_left(spool)


async def test_a_reader_who_leaves_before_the_first_byte_leaves_no_file(serve, spool) -> None:  # noqa: F811
    response = await _open(serve, GOOD)

    async def gone(_message: dict) -> None:
        raise OSError("client left")

    with pytest.raises((OSError, ClientDisconnect)):
        await _send(response, gone)
    assert _nothing_left(spool)


async def test_a_type_with_a_limit_is_refused_before_it_is_read(serve, spool) -> None:  # noqa: F811
    with patch.object(router, "_relay_cap", return_value=SIZE - 1), pytest.raises(HTTPException) as refused:
        _ = await _open(serve, GOOD)
    assert refused.value.status_code == 413
    assert _nothing_left(spool)


async def test_a_full_disk_is_a_reason_to_try_again(serve, spool) -> None:  # noqa: F811
    with patch.object(spool, "reserve", side_effect=sp.SpoolBudgetFull("no room")), pytest.raises(HTTPException) as refused:
        _ = await _open(serve, GOOD)
    assert (refused.value.status_code, refused.value.headers) == (503, {"Retry-After": "30"})
    assert _nothing_left(spool)


async def test_a_preview_is_made_from_the_bytes(serve, spool) -> None:  # noqa: F811
    converted = AsyncMock(return_value=Response(content=b"%PDF"))
    with (
        patch.object(router, "get_pdf_conversion_info", return_value=(True, "a.pptx", "pptx")),
        patch.object(router, "convert_buffer_to_pdf_stream", converted),
    ):
        _ = await _open(serve, GOOD, convert_to=MimeTypes.PDF.value)
    assert converted.await_args.args[0] == b"x" * SIZE
    assert _nothing_left(spool)


@pytest.mark.parametrize("answer", ["raw bytes", "a list of numbers"])
async def test_a_json_file_is_given_as_it_was_stored(serve, spool, answer: str) -> None:  # noqa: F811
    """Storage names every file's bytes octet-stream; a version of it from before that wrote them as numbers."""
    stored = b'{\n  "data": "x",  "b": 1\n}\n'

    async def handler(_request: web.Request) -> web.Response:
        if answer == "raw bytes":
            return web.Response(body=stored, content_type="application/octet-stream")
        return web.json_response({"data": list(stored)})

    response = await _open(serve, hashlib.sha256(stored).hexdigest(), handler)
    assert response.body == stored
    assert _nothing_left(spool)
