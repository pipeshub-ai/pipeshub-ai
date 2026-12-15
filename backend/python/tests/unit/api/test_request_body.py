"""Hand-read JSON bodies: 400 when the body cannot be read as an object, 422 when a text field is not text."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from httpx import Response
from starlette.requests import ClientDisconnect

from app.api.request_body import (
    CLIENT_LEFT,
    NOT_JSON,
    NOT_OBJECT,
    json_object,
    read_json_object,
    text_field,
)

DEEP = b"[" * 100_000 + b"]" * 100_000


def _refusal(call) -> HTTPException:
    with pytest.raises(HTTPException) as e:
        call()
    return e.value


# --- json_object (routes that read the bytes) ---------------------------------------------------

def test_json_object_returns_the_object() -> None:
    assert json_object(b'{"name": "Jira", "n": 1}') == {"name": "Jira", "n": 1}


@pytest.mark.parametrize("raw", [b"[1]", b'"text"', b"1", b"null", b"true"])
def test_json_object_refuses_a_body_that_is_not_an_object(raw) -> None:
    e = _refusal(lambda: json_object(raw))
    assert (e.status_code, e.detail) == (400, NOT_OBJECT)


@pytest.mark.parametrize("raw", [b"", b"   ", b'{"name": ', b"not json{", b'{"name": "\xff\xfe"}', DEEP])
def test_json_object_refuses_a_body_that_is_not_json(raw) -> None:
    e = _refusal(lambda: json_object(raw))
    assert (e.status_code, e.detail) == (400, NOT_JSON)


# --- read_json_object through a real request ----------------------------------------------------

@pytest.fixture
def client() -> TestClient:
    app = FastAPI()

    @app.post("/required")
    async def required(request: Request) -> dict:
        return await read_json_object(request)

    @app.post("/optional")
    async def optional(request: Request) -> dict:
        return await read_json_object(request, required=False)

    return TestClient(app, raise_server_exceptions=False)


def _post(client: TestClient, path: str, raw: bytes) -> Response:
    return client.post(path, content=raw, headers={"content-type": "application/json"})


@pytest.mark.parametrize("path", ["/required", "/optional"])
def test_read_json_object_returns_the_object(client, path) -> None:
    resp = _post(client, path, b'{"depth": 2}')
    assert (resp.status_code, resp.json()) == (200, {"depth": 2})


@pytest.mark.parametrize("path", ["/required", "/optional"])
@pytest.mark.parametrize("raw,detail", [
    (b'{"name": ', NOT_JSON),
    (b'{"name": "\xff\xfe"}', NOT_JSON),
    (DEEP, NOT_JSON),
    (b"[1]", NOT_OBJECT),
    (b"null", NOT_OBJECT),
])
def test_read_json_object_refuses_an_unreadable_body(client, path, raw, detail) -> None:
    resp = _post(client, path, raw)
    assert (resp.status_code, resp.json()) == (400, {"detail": detail})


@pytest.mark.parametrize("raw", [b"", b"  \n\t"])
def test_a_required_body_that_is_empty_is_refused(client, raw) -> None:
    resp = _post(client, "/required", raw)
    assert (resp.status_code, resp.json()) == (400, {"detail": NOT_JSON})


@pytest.mark.parametrize("raw", [b"", b"  \n\t"])
def test_an_optional_body_that_is_empty_or_blank_is_no_body(client, raw) -> None:
    resp = _post(client, "/optional", raw)
    assert (resp.status_code, resp.json()) == (200, {})


async def test_an_optional_body_is_told_empty_from_the_decode_error_without_a_second_read() -> None:
    request = MagicMock()
    request.json = AsyncMock(side_effect=json.JSONDecodeError("Expecting value", "", 0))
    assert await read_json_object(request, required=False) == {}
    request.body.assert_not_called()


@pytest.mark.parametrize("required", [True, False])
async def test_a_client_that_left_before_the_body_ended_is_a_400(required) -> None:
    request = MagicMock()
    request.json = AsyncMock(side_effect=ClientDisconnect())
    with pytest.raises(HTTPException) as e:
        await read_json_object(request, required=required)
    assert (e.value.status_code, e.value.detail) == (400, CLIENT_LEFT)


async def test_an_error_that_is_not_about_the_body_is_not_turned_into_a_400() -> None:
    request = MagicMock()
    request.json = AsyncMock(side_effect=RuntimeError("client went away"))
    with pytest.raises(RuntimeError):
        await read_json_object(request, required=False)


# --- text_field ---------------------------------------------------------------------------------

@pytest.mark.parametrize("body,expected", [
    ({}, ""),
    ({"instanceName": None}, ""),
    ({"instanceName": ""}, ""),
    ({"instanceName": "  Jira  "}, "Jira"),
])
def test_text_field_reads_text(body, expected) -> None:
    assert text_field(body, "instanceName") == expected


@pytest.mark.parametrize("value", [5, 0, False, True, 1.5, ["Jira"], {"name": "Jira"}])
def test_text_field_refuses_another_type_without_echoing_it(value) -> None:
    e = _refusal(lambda: text_field({"instanceName": value}, "instanceName"))
    assert (e.status_code, e.detail) == (422, "instanceName must be text.")
