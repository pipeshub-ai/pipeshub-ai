"""The record handler downloads a repository connector's file as its own bytes, and any other file as before.

A file served as ``application/json`` is decoded by the HTTP client unless the call says it is a raw file: a repository's
`.json` is indexed as its lines, which a decoded body (one re-ordered line) cannot give.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web

from app.utils.api_call import make_api_call
from tests.unit.modules.parsers.real_files.new_type_harness import handler_run

BODY = b'{\n  "zeta": 1,\n  "alpha": [\n    1,\n    2\n  ]\n}\n'
HANDLER = "app.services.messaging.kafka.handlers.record"


@pytest.fixture
async def served_json(unused_tcp_port: int):  # noqa: ANN201
    async def handler(_request: web.Request) -> web.Response:
        return web.Response(body=BODY, content_type="application/json")

    app = web.Application()
    app.router.add_get("/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
    yield f"http://127.0.0.1:{unused_tcp_port}/stream"
    await runner.cleanup()


async def _download(url: str, **who: str | None) -> list[Any]:
    """What the handler's connector-stream download got back from a real server, for one delivery."""
    got: list[Any] = []

    async def real(**kwargs: Any) -> dict:  # noqa: ANN401
        kwargs["route"] = url
        result = await make_api_call(**kwargs)
        got.append(result)
        return result

    with patch(f"{HANDLER}.make_api_call", side_effect=real), \
         patch(f"{HANDLER}.generate_jwt", new_callable=AsyncMock, return_value="t"):
        await handler_run("json", "application/json", BODY, name="a.json", signed_url_fails=True, **who)
    return got


@pytest.mark.parametrize("who", [
    {"stored_connector": "GITHUB"}, {"payload_connector": "GITLAB"}, {"stored_connector": "LOCAL REPOSITORY"},
    {"stored_connector": "GITHUB TEAMS", "payload_connector": "GITHUB TEAMS"},
], ids=["stored-only", "payload", "local-repo", "both"])
async def test_a_repository_file_is_downloaded_as_its_bytes(served_json: str, who: dict[str, str]) -> None:
    """The stored connector counts when the payload omits it (a parse-now event), as the event handler's routing does."""
    got = await _download(served_json, **who)
    assert got == [{"is_json": False, "data": BODY}]


@pytest.mark.parametrize("who", [{"stored_connector": "DRIVE"}, {"payload_connector": "DRIVE"}, {}], ids=["drive", "payload", "none"])
async def test_any_other_json_file_is_decoded_as_before(served_json: str, who: dict[str, str]) -> None:
    got = await _download(served_json, **who)
    assert got == [{"is_json": True, "data": {"zeta": 1, "alpha": [1, 2]}}]


async def test_the_flag_the_handler_passes_follows_the_connector() -> None:
    seen: list[dict[str, Any]] = []

    async def spy(**kwargs: Any) -> dict:  # noqa: ANN401
        seen.append(kwargs)
        return {"is_json": False, "data": BODY}

    for who, expected in [({"stored_connector": "GITLAB"}, True), ({"stored_connector": "DRIVE"}, False), ({}, False)]:
        seen.clear()
        with patch(f"{HANDLER}.make_api_call", side_effect=spy), \
             patch(f"{HANDLER}.generate_jwt", new_callable=AsyncMock, return_value="t"):
            await handler_run("json", "application/json", BODY, name="a.json", signed_url_fails=True, **who)
        assert [call["raw_body"] for call in seen] == [expected], who
