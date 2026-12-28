"""What authentication reads of a request body while it looks for ``replaceUnreadable``."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.middlewares.token_policy import AuthTokenType
from app.config.replace_unreadable import bind_grant, current_grant
from app.core.org_context import OrgContext, bind

MEGABYTE = 1_000_000
ADMIN = {"role": "admin", "token_type": AuthTokenType.REGULAR.value}
PUSH = {"role": "admin", "isOAuth": True, "oauthScopes": ["connector:ingest"]}


class Wire:
    """A JSON body sent in chunks with no declared length; ``taken`` counts what has been read off it."""

    def __init__(self, *chunks: bytes) -> None:
        self.chunks, self.taken = list(chunks), 0

    async def receive(self) -> dict[str, Any]:
        chunk = self.chunks[self.taken]
        self.taken += 1
        return {"type": "http.request", "body": chunk, "more_body": self.taken < len(self.chunks)}

    def request(self) -> Request:
        return Request({"type": "http", "method": "POST", "path": "/x",
                        "headers": [(b"content-type", b"application/json")]}, self.receive)


async def granted(request: Request, user: dict) -> bool:
    with bind(OrgContext("o1", "u1", "user", "test", "t")):
        await bind_grant(request, user)
    return current_grant() is not None


@pytest.mark.parametrize("user", [PUSH, {"role": "member", "token_type": AuthTokenType.REGULAR.value}, None],
                         ids=["push-token", "member", "nobody"])
async def test_the_body_of_a_caller_who_cannot_be_granted_is_not_read(user: dict | None) -> None:
    wire = Wire(b'{"replaceUnreadable": true}')

    assert not await granted(wire.request(), user)

    assert wire.taken == 0


async def test_an_admins_chunked_body_is_read_no_further_than_a_megabyte_and_arrives_whole() -> None:
    chunks = [b'{"replaceUnreadable": true, "x": "', *[b"a" * (MEGABYTE // 4)] * 40, b'"}']
    wire = Wire(*chunks)
    request = wire.request()

    assert not await granted(request, ADMIN)

    assert wire.taken == 5  # the first chunk and four quarters pass the limit
    assert await request.body() == b"".join(chunks)


async def test_an_admins_small_chunked_body_grants_and_is_still_there_for_the_route() -> None:
    wire = Wire(b'{"replaceUnreadable":', b" true}")
    request = wire.request()

    assert await granted(request, ADMIN)

    assert await request.body() == b'{"replaceUnreadable": true}'


@pytest.mark.parametrize("size", [10, 3 * MEGABYTE], ids=["small", "over-the-limit"])
async def test_a_route_behind_a_middleware_that_authenticated_reads_the_whole_body(size: int) -> None:
    """As the connectors service is built: authentication is an HTTP middleware, the route reads after it."""
    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request: Request, call_next):  # noqa: ANN202
        await granted(request, ADMIN)
        return await call_next(request)

    @app.post("/echo")
    async def echo(request: Request) -> dict:
        return {"length": len(await request.body())}

    body = json.dumps({"x": "a" * size}).encode()

    async def chunked():  # noqa: ANN202
        for at in range(0, len(body), 65_536):
            yield body[at:at + 65_536]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        answer = await client.post("/echo", content=chunked(), headers={"content-type": "application/json"})

    assert answer.json() == {"length": len(body)}
