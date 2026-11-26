"""The connector document listing of the storage service (``StorageDocuments.page_connector_documents``)."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.services.storage_documents import (
    ConnectorDocument,
    StorageDocuments,
    StorageUploadError,
    parse_connector_documents,
)


def test_parse_keeps_string_tags_and_skips_rows_without_an_id() -> None:
    docs, nxt = parse_connector_documents({
        "documents": [
            {"documentId": "d1", "documentName": "k1", "documentPath": "o/PipesHub/x", "createdAt": 5,
             "tags": {"connectorId": "kb1", "n": 1}},
            {"documentId": "", "documentName": "k2"},
            {"documentName": "k3"},
            {"documentId": "d4", "documentName": None, "documentPath": None, "createdAt": None, "tags": None},
        ],
        "next": "d4",
    })
    assert docs == [
        ConnectorDocument(document_id="d1", document_name="k1", document_path="o/PipesHub/x", created_at=5,
                          tags={"connectorId": "kb1"}),
        ConnectorDocument(document_id="d4", document_name=None, document_path=None, created_at=None, tags={}),
    ]
    assert nxt == "d4"
    assert parse_connector_documents({"documents": [], "next": None}) == ([], None)
    assert parse_connector_documents("nope") == ([], None)


class _Storage:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.payload, self.status = payload, status
        self.requests: list[tuple[str, dict[str, str], str | None]] = []

    async def handler(self, request: web.Request) -> web.Response:
        self.requests.append((request.match_info["connector_id"], dict(request.query), request.headers.get("Authorization")))
        return web.json_response(self.payload, status=self.status)


async def _page(
    storage: _Storage, *, path: str | None, after: str | None, limit: int,
) -> tuple[list[ConnectorDocument], str | None]:
    app = web.Application()
    app.router.add_get("/api/v1/document/internal/connector/{connector_id}/documents", storage.handler)
    async with TestServer(app) as server:
        sd = StorageDocuments(AsyncMock(), logging.getLogger("t"))
        with patch.object(StorageDocuments, "_storage_url", AsyncMock(return_value=str(server.make_url("")).rstrip("/"))), \
             patch("app.services.storage_documents.generate_jwt", AsyncMock(return_value="tok")):
            return await sd.page_connector_documents("org1", "kb1", path=path, after=after, limit=limit)


async def test_sends_the_folder_cursor_and_limit_with_a_storage_token() -> None:
    storage = _Storage({"documents": [{"documentId": "d1", "documentName": "k1", "createdAt": 7, "tags": {}}], "next": None})

    docs, nxt = await _page(storage, path="PipesHub/KnowledgeBase/push/kb1", after="d0", limit=200)

    assert [d.document_id for d in docs] == ["d1"] and nxt is None
    assert storage.requests == [
        ("kb1", {"limit": "200", "path": "PipesHub/KnowledgeBase/push/kb1", "after": "d0"}, "Bearer tok"),
    ]


async def test_first_page_without_a_folder_sends_only_the_limit() -> None:
    storage = _Storage({"documents": [], "next": None})

    await _page(storage, path=None, after=None, limit=10)

    assert storage.requests[0][1] == {"limit": "10"}


@pytest.mark.parametrize("status", [400, 401, 404, 500])
async def test_any_other_answer_raises(status: int) -> None:
    with pytest.raises(StorageUploadError) as raised:
        await _page(_Storage({"error": "x"}, status=status), path=None, after=None, limit=10)
    assert raised.value.status == status


async def test_an_unreachable_service_raises() -> None:
    sd = StorageDocuments(AsyncMock(), logging.getLogger("t"))
    with patch.object(StorageDocuments, "_storage_url", AsyncMock(return_value="http://127.0.0.1:9")), \
         patch("app.services.storage_documents.generate_jwt", AsyncMock(return_value="tok")), \
         pytest.raises(StorageUploadError, match="could not be reached"):
        await sd.page_connector_documents("org1", "kb1", path=None, after=None, limit=10)
