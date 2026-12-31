"""The endpoint refuses a bad grant and an oversized body before it reads the body."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

from app.services.paid_calls import app as app_module
from app.services.paid_calls.admission import MAX_REQUEST_BYTES
from app.services.paid_calls.grant import GRANT_HEADER
from app.services.paid_calls.interface import TablePurpose
from app.services.paid_calls.table_sites import MAX_VARIABLE_CHARS
from tests.unit.services.paid_calls.support import caps, grant_token, make_world

if TYPE_CHECKING:
    from starlette.types import ASGIApp

OCR_PAGE = "/paid/v1/ocr/page"
JSON_ROUTES = ["/paid/v1/runs", "/paid/v1/runs/close", "/paid/v1/table/call"]
MULTIPART = "multipart/form-data; boundary=b"
PART = b'--b\r\nContent-Disposition: form-data; name="image"; filename="p"\r\nContent-Type: image/png\r\n\r\n'


async def _post(
    app: ASGIApp, path: str, *, grant: str | None = None, length: int | None = None, chunks: list[bytes] | None = None,
) -> tuple[int, dict, int]:
    """``(status, body, body messages read)`` of a raw ASGI request: an HTTP client would hide what the app reads."""
    chunks = chunks or [b"{}"]
    headers = [(b"content-type", (MULTIPART if path == OCR_PAGE else "application/json").encode())]
    if grant is not None:
        headers.append((GRANT_HEADER.lower().encode(), grant.encode()))
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    read = 0
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal read
        if read >= len(chunks):
            return {"type": "http.disconnect"}
        read += 1
        return {"type": "http.request", "body": chunks[read - 1], "more_body": read < len(chunks)}

    async def send(message: dict) -> None:
        sent.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": headers,
        "client": ("127.0.0.1", 1), "server": ("core", 80),
    }, receive, send)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], json.loads(body), read


@pytest.mark.parametrize("path", [OCR_PAGE, *JSON_ROUTES])
@pytest.mark.parametrize(("name", "status", "code"), [
    ("missing", 401, "missing_grant"),
    ("not_a_jwt", 401, "invalid_token"),
    ("expired", 401, "expired"),
    ("wrong_scope", 403, "scope_not_accepted"),
])
async def test_a_bad_grant_is_refused_with_no_body_read(path: str, name: str, status: int, code: str) -> None:
    grant = {
        "missing": None,
        "not_a_jwt": "not-a-jwt",
        "expired": grant_token(plan=caps(), ttl=-10),
        "wrong_scope": grant_token(plan=caps(), scopes=["fetch:config"]),
    }[name]
    answered, body, read = await _post(make_world().app, path, grant=grant, length=2)
    assert (answered, body["error"]["code"], read) == (status, code, 0)


@pytest.mark.parametrize("path", [OCR_PAGE, *JSON_ROUTES])
async def test_a_declared_oversized_body_is_413_with_no_body_read(path: str) -> None:
    status, _body, read = await _post(
        make_world().app, path, grant=grant_token(plan=caps()), length=MAX_REQUEST_BYTES + 1,
    )
    assert (status, read) == (413, 0)


async def test_a_page_without_a_declared_length_is_stopped_once_it_passes_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_module, "MAX_REQUEST_BYTES", 4096, raising=False)
    world = make_world()
    chunks = [PART, *[b"x" * 1024] * 50, b"\r\n--b--\r\n"]
    status, _body, read = await _post(world.app, OCR_PAGE, grant=grant_token(plan=caps()), chunks=chunks)
    assert status == 413
    assert read == 5, "the part header and four chunks: the rest is never read"
    assert world.reader.calls == []


def test_the_largest_table_call_core_accepts_fits_the_body_limit() -> None:
    """The limit must never refuse what ``check_variables`` allows: the worst character takes six bytes in JSON."""
    body = {"purpose": TablePurpose.CSV_HEADER_DETECTION.value, "variables": {"rows_text": "\x01" * MAX_VARIABLE_CHARS}}
    assert len(httpx.Request("POST", "http://core", json=body).content) <= app_module.MAX_TABLE_BODY_BYTES


async def test_health_needs_no_grant() -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_world().app)) as client:
        assert (await client.get("http://core/health")).status_code == 200
