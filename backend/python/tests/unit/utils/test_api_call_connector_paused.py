"""A stream's 429 can say its wait holds for the whole connector, and the indexer's error keeps that.

``X-Source-Paused-Scope: connector`` is only meaningful on a 429 with Retry-After. Both ways the indexer reads a
connector stream (``make_api_call`` and ``relay_stored_file``) carry it on ``ApiCallError.connector_paused``.
"""
from __future__ import annotations

import time

import pytest
from aiohttp import web
from fastapi import HTTPException

from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.connectors.sources.atlassian.core.quota import AtlassianQuotaExhausted
from app.utils.api_call import ApiCallError, make_api_call, relay_stored_file
from tests.unit.services.messaging.spool_support import serve  # noqa: F401

# Spelled out: the header is the contract between the connectors service and indexing.
SOURCE_PAUSED_SCOPE_HEADER = "X-Source-Paused-Scope"


def _answer(headers: dict[str, str]):  # noqa: ANN202
    async def handler(_request: web.Request) -> web.Response:
        return web.json_response({"detail": "Too many requests"}, status=429, headers=headers)

    return handler


@pytest.mark.parametrize("read", ["make_api_call", "relay_stored_file"])
@pytest.mark.parametrize(("header", "paused"), [("connector", True), (None, False), ("record", False)])
async def test_both_reads_keep_the_connector_pause(serve, read: str, header: str | None, paused: bool) -> None:  # noqa: F811
    headers = {"Retry-After": "1800", **({SOURCE_PAUSED_SCOPE_HEADER: header} if header else {})}
    serve.add("/s", _answer(headers))
    base = await serve.up()
    with pytest.raises(ApiCallError) as raised:
        if read == "make_api_call":
            await make_api_call(f"{base}/s", "t")
        else:
            await relay_stored_file(f"{base}/s", "t", media_type="text/plain")

    assert raised.value.status_code == 429
    assert raised.value.retry_after_seconds == 1800
    assert getattr(raised.value, "connector_paused", False) is paused


class TestMarkConnectorPaused:
    def test_a_429_with_retry_after_is_marked(self) -> None:
        from app.connectors.core.base.error.stream_errors import mark_connector_paused

        exc = mark_connector_paused(HTTPException(429, "slow down", headers={"Retry-After": "60"}))
        assert exc.headers == {"Retry-After": "60", SOURCE_PAUSED_SCOPE_HEADER: "connector"}

    @pytest.mark.parametrize(
        "exc",
        [
            HTTPException(429, "slow down"),
            HTTPException(403, "denied", headers={"Retry-After": "60"}),
            HTTPException(404, "gone"),
        ],
        ids=["429 without Retry-After", "403", "404"],
    )
    def test_anything_else_is_left_alone(self, exc: HTTPException) -> None:
        from app.connectors.core.base.error.stream_errors import mark_connector_paused

        before = dict(exc.headers or {})
        assert mark_connector_paused(exc) is exc
        assert dict(exc.headers or {}) == before


def test_a_spent_confluence_quota_pauses_the_connector() -> None:
    exc = ConfluenceConnector._quota_http_error(AtlassianQuotaExhausted(time.time() + 600))
    assert exc.status_code == 429
    assert 590 <= int(exc.headers["Retry-After"]) <= 600
    assert exc.headers[SOURCE_PAUSED_SCOPE_HEADER] == "connector"
