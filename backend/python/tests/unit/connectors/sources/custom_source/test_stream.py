"""A custom source item is served from our own stored copy, with secrets removed."""

import json
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.config import file_types
from app.connectors.sources.custom_source import stream
from app.connectors.sources.custom_source.contract import FILE_TYPES
from app.services.storage_documents import StorageUploadError

DOC = "a" * 24
# Built here so that no secret scanner reports this file.
AWS = "AKIA" + "Q3EXAMPL7TESTKEY"[:16]
GITHUB = "ghp_" + "a1B2c3D4" * 5
PASSWORD = "Zx9" + "kQ2mVb7pLw4"
PUSHED_URL = "http://169.254.169.254/latest"


class _Read:
    def __init__(self, content: bytes) -> None:
        self.content = content
        self.closed = False

    async def chunks(self, size: int = 64 * 1024) -> AsyncIterator[bytes]:
        for start in range(0, len(self.content), size):
            yield self.content[start:start + size]

    async def close(self) -> None:
        self.closed = True


class _Storage:
    def __init__(self, content: bytes = b"", *, missing: bool = False, fails: bool = False) -> None:
        self.content, self.missing, self.fails = content, missing, fails
        self.asked: list[tuple[str, str]] = []
        self.read = _Read(content)

    def __call__(self, *_args: object) -> "_Storage":
        return self

    async def info(self, org_id: str, document_id: str, *, verify: bool = False) -> SimpleNamespace:
        self.asked.append((org_id, document_id))
        if self.fails:
            raise StorageUploadError("down")
        return None if self.missing else SimpleNamespace(is_deleted=False)

    async def open_bound(self, org_id: str, document_id: str, info: object, **kwargs: object) -> _Read:
        self.asked.append((org_id, document_id))
        assert kwargs == {"verified": False}
        return self.read


def _record(mime: str = "text/plain", **over: object) -> SimpleNamespace:
    fields = {
        "id": "r1", "org_id": "org-1", "record_name": "docker-compose.yml", "mime_type": mime,
        "storage_document_id": DOC, "external_record_id": "caller-id",
        "weburl": PUSHED_URL, "signed_url": PUSHED_URL, "fetch_signed_url": PUSHED_URL,
    }
    return SimpleNamespace(**{**fields, **over})


async def _serve(monkeypatch: pytest.MonkeyPatch, storage: _Storage, record: SimpleNamespace) -> tuple:
    monkeypatch.setattr(stream, "StorageDocuments", storage)
    response = await stream.stream_stored_content(record, config_service=object(), logger=logging.getLogger("t"))
    chunks = [chunk async for chunk in response.body_iterator]
    return response, chunks


COMPOSE = f"""services:
  db:
    environment:
      POSTGRES_PASSWORD: {PASSWORD}
      AWS_ACCESS_KEY_ID: {AWS}
  api:
    environment:
      - DB_PASSWORD={PASSWORD}
      - "API_TOKEN={PASSWORD}"
      - GH={GITHUB}
    ports:
      - "8080:80"
""".encode()


@pytest.mark.parametrize("mime", ["text/plain", "application/octet-stream", "application/yaml", "", "image/png"])
async def test_secrets_of_a_compose_file_are_removed_whatever_its_type(monkeypatch, mime) -> None:
    _, chunks = await _serve(monkeypatch, _Storage(COMPOSE), _record(mime))
    body = b"".join(chunks).decode()
    for secret in (PASSWORD, AWS, GITHUB):
        assert secret not in body
    assert '- "8080:80"' in body and "DB_PASSWORD=" in body


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8-sig", "latin-1"])
async def test_secrets_are_removed_in_other_encodings(monkeypatch, encoding) -> None:
    content = f"caf\u00e9\npassword = {PASSWORD}\n{AWS}\n".encode(encoding)
    _, chunks = await _serve(monkeypatch, _Storage(content), _record())
    body = b"".join(chunks)
    assert PASSWORD.encode() not in body and AWS.encode() not in body
    assert PASSWORD.encode("utf-16-le") not in body


async def test_secrets_are_removed_past_the_code_file_scan_limit(monkeypatch) -> None:
    content = b"a line of notes\n" * 600_000 + f"password = {PASSWORD}\n".encode()
    assert len(content) > 8 * 1024 * 1024
    _, chunks = await _serve(monkeypatch, _Storage(content), _record())
    assert PASSWORD.encode() not in b"".join(chunks)
    assert len(chunks) > 100, "served in chunks"


async def test_every_string_of_a_blocks_body_is_redacted(monkeypatch) -> None:
    image = "data:image/png;base64,iVBORw0KGgo/" + AWS + "/AAAA"
    blocks = {
        "blocks": [
            {"type": "text", "data": f"the key is {AWS}"},
            {"type": "text", "data": f"one\npassword: {PASSWORD}"},
            {"type": "table_row", "data": {"cells": {"api_token": PASSWORD, "note": "keep \u00e9"}}},
            {"type": "image", "data": {"uri": image}},
        ],
        "block_groups": [{"data": GITHUB, "name": "x"}],
    }
    content = json.dumps(blocks, separators=(",", ":")).encode()
    _, chunks = await _serve(monkeypatch, _Storage(content), _record("application/blocks"))
    served = json.loads(b"".join(chunks))
    text = json.dumps(served)
    assert PASSWORD not in text and GITHUB not in text
    assert served["blocks"][0]["data"].startswith("the key is ") and AWS not in served["blocks"][0]["data"]
    assert served["blocks"][2]["data"]["cells"]["note"] == "keep \u00e9"
    assert served["blocks"][3]["data"]["uri"] == image


async def test_a_minified_json_file_is_redacted_and_not_labelled_json(monkeypatch) -> None:
    content = json.dumps({"host": "db", "nested": [{"client_secret": PASSWORD}]}, separators=(",", ":")).encode()
    response, chunks = await _serve(monkeypatch, _Storage(content), _record("application/json"))
    assert PASSWORD.encode() not in b"".join(chunks)
    # The indexer decodes an application/json answer instead of reading the file's bytes.
    assert "application/json" not in response.headers["content-type"]


async def test_content_without_a_secret_is_served_byte_for_byte(monkeypatch) -> None:
    content = b'{ "b" : 1,\r\n "a": "caf\xe9" }\r\n'
    response, chunks = await _serve(monkeypatch, _Storage(content), _record("application/json"))
    assert b"".join(chunks) == content
    assert response.headers["content-length"] == str(len(content))


@pytest.mark.parametrize("head", [b"%PDF-1.7\n", b"PK\x03\x04", b"\x89PNG\r\n\x1a\n"])
async def test_a_binary_file_is_relayed_in_chunks_unchanged(monkeypatch, head) -> None:
    content = head + b"\x00\x01" * 200_000
    storage = _Storage(content)
    _, chunks = await _serve(monkeypatch, storage, _record("application/octet-stream"))
    assert b"".join(chunks) == content and len(chunks) > 1
    assert max(map(len, chunks)) <= 64 * 1024
    assert storage.asked == [("org-1", DOC), ("org-1", DOC)]


async def test_a_large_pdf_is_relayed_however_storage_cuts_its_first_bytes(monkeypatch) -> None:
    content = b"%PDF-1.7\n" + b"\x00\xff" * (stream.MAX_TEXT_BYTES // 2 + 1)

    class _Cut(_Read):
        async def chunks(self, size: int = 64 * 1024) -> AsyncIterator[bytes]:
            yield self.content[:1]
            yield self.content[1:3]
            yield self.content[3:]

    storage = _Storage(content)
    storage.read = _Cut(content)
    _, chunks = await _serve(monkeypatch, storage, _record("application/pdf"))
    assert b"".join(chunks) == content


async def test_text_over_the_limit_is_refused_not_served_unread(monkeypatch) -> None:
    monkeypatch.setattr(stream, "MAX_TEXT_BYTES", 100_000)
    storage = _Storage(b"x" * 200_000)
    with pytest.raises(HTTPException) as refused:
        await _serve(monkeypatch, storage, _record())
    assert refused.value.status_code == 413 and storage.read.closed


@pytest.mark.parametrize("over", [
    {"storage_document_id": None},
    {"storage_document_id": "../../../internal/x"},
    {"storage_document_id": PUSHED_URL},
    {"org_id": ""},
])
async def test_without_our_copy_nothing_is_fetched(monkeypatch, over) -> None:
    storage = _Storage(b"x")
    with pytest.raises(HTTPException) as refused:
        await _serve(monkeypatch, storage, _record(**over))
    assert refused.value.status_code == 404
    assert storage.asked == []


@pytest.mark.parametrize(("storage", "status"), [(_Storage(missing=True), 404), (_Storage(fails=True), 502)])
async def test_a_copy_that_cannot_be_read_is_an_error(monkeypatch, storage, status) -> None:
    with pytest.raises(HTTPException) as refused:
        await _serve(monkeypatch, storage, _record())
    assert refused.value.status_code == status


async def test_the_source_type_streams_its_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """Indexing asks the connector for the content, so the connector must hand it on."""
    from unittest.mock import AsyncMock, MagicMock

    from app.connectors.sources.custom_source import connector as module

    answer, stream = MagicMock(), AsyncMock()
    stream.return_value = answer
    monkeypatch.setattr(module, "stream_stored_content", stream)
    source = module.CustomSourceConnector.__new__(module.CustomSourceConnector)
    source.config_service, source.logger = MagicMock(), MagicMock()
    record = MagicMock()

    assert await source.stream_record(record) is answer
    stream.assert_awaited_once_with(record, config_service=source.config_service, logger=source.logger)


@pytest.mark.parametrize("head", [b"%PDF-1.7\n", b"PK\x03\x04", b"\xd0\xcf\x11\xe0", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff\xe0"])
@pytest.mark.parametrize("mime", ["text/plain", "application/blocks", "application/json", "text/markdown"])
async def test_a_binary_file_declared_as_text_is_relayed_unchanged(monkeypatch, head, mime) -> None:
    content = head + b"\x00\xe2\xe3\xcf\xd3\n" + f"token: {PASSWORD}\n".encode()
    _, chunks = await _serve(monkeypatch, _Storage(content), _record(mime))
    assert b"".join(chunks) == content


@pytest.mark.parametrize("head", [b"%PDF-1.7", b"PK\x03\x04"])
@pytest.mark.parametrize("mime", ["text/plain", "application/blocks", "application/json", "text/markdown"])
async def test_text_that_starts_like_a_pdf_or_zip_is_still_scanned(monkeypatch, head, mime) -> None:
    content = head + f"\ntoken: {PASSWORD}\n".encode()
    _, chunks = await _serve(monkeypatch, _Storage(content), _record(mime))
    assert PASSWORD.encode() not in b"".join(chunks)


async def test_a_character_cut_at_the_first_chunk_does_not_make_text_binary() -> None:
    assert not stream._is_binary(b"%PDF- notes " + "é".encode()[:1], "text/plain")


@pytest.mark.parametrize("start", [b"RIFF raff\n", b"GIF89a notes\n"])
async def test_text_that_only_looks_binary_is_still_scanned(monkeypatch, start) -> None:
    _, chunks = await _serve(monkeypatch, _Storage(start + f"token: {PASSWORD}\n".encode()), _record("text/plain"))
    assert PASSWORD.encode() not in b"".join(chunks)


@pytest.mark.parametrize("mime", sorted({file_types.by_extension(e).canonical_mime for e in FILE_TYPES
                                         if file_types.by_extension(e).route is file_types.Route.CODE}))
async def test_source_code_that_only_looks_binary_is_still_scanned(monkeypatch, mime) -> None:
    _, chunks = await _serve(monkeypatch, _Storage(f"GIF89a = 1\ntoken: {PASSWORD}\n".encode()), _record(mime))
    assert PASSWORD.encode() not in b"".join(chunks)


def test_every_type_that_ended_like_text_still_counts_as_text() -> None:
    mimes = {m for kind in file_types.FILE_TYPES for m in kind.mimes} | {"application/blocks", "application/toml"}
    ended_like_text = {m for m in mimes if m.startswith("text/") or m.endswith(("json", "xml", "yaml", "toml")) or m == "application/blocks"}
    assert {m for m in ended_like_text if not stream._declares_text(m)} == set()
    pictures_and_documents = {file_types.by_extension(e).canonical_mime for e in ("pdf", "docx", "xlsx", "epub", "png", "jpg", "gif", "webp")}
    assert not any(stream._declares_text(m) for m in pictures_and_documents)


@pytest.mark.parametrize(("picture", "mime"), [
    (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff", "image/gif"),
    (b"RIFF\x24\x00\x00\x00WEBPVP8 \x18\x00\x00\x00\x30\x01\x00\x9d", "image/webp"),
])
async def test_a_real_gif_or_webp_is_relayed_unchanged(monkeypatch, picture, mime) -> None:
    content = picture + f"\ntoken: {PASSWORD}\n".encode()
    _, chunks = await _serve(monkeypatch, _Storage(content), _record(mime))
    assert b"".join(chunks) == content
