"""A request that sends a credential header twice is refused before any check reads it (docs/logging.md,
``repeated_header``).

Requests go in as raw ASGI scopes, so repeated header lines reach the gate exactly as uvicorn delivers them. Tokens are
really signed; only Node's caller-role lookup is faked (httpx.MockTransport).
"""

from __future__ import annotations

import functools
import json
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
import jwt
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from app.api.middlewares import auth as auth_module
from app.api.middlewares.auth import authMiddleware

if TYPE_CHECKING:
    from collections.abc import Iterator

    from starlette.responses import Response

JWT_SECRET = "session-secret-for-single-header-tests"
SCOPED_SECRET = "scoped-secret-for-single-header-tests"
REFUSED = (401, {"detail": "Send each credential header only once."})


class _Config:
    async def get_config(self, key: str, **kwargs: object) -> object:
        if "secret" in key.lower():
            return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}
        return None  # the default Node endpoint; no session-ended record


def _sign(user: str) -> str:
    now = int(time.time())
    claims = {"userId": user, "orgId": "o1", "role": "member", "iat": now, "sst": now * 1000, "exp": now + 600}
    return jwt.encode(claims, JWT_SECRET, "HS256")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """Two signed tokens Node knows, the tokens Node was asked about, and the routes that ran."""
    t1, t2 = _sign("u1"), _sign("u2")
    world = SimpleNamespace(t1=t1, t2=t2, node_calls=[], routes_run=[])

    def node(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        world.node_calls.append(token)
        if token in (t1, t2):
            return httpx.Response(200, json={"role": "member"})
        return httpx.Response(401, json={"error": "refused"})

    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(node))
    )
    auth_module._session_checks.clear()
    yield world
    auth_module._session_checks.clear()


def _app(world: SimpleNamespace) -> FastAPI:
    app = FastAPI()
    app.container = SimpleNamespace(logger=lambda: logging.getLogger("test-single-header"), config_service=_Config)

    @app.middleware("http")
    async def authenticate(request: Request, call_next) -> Response:
        try:
            await authMiddleware(request)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)
        return await call_next(request)

    @app.get("/whoami")
    async def whoami(request: Request) -> dict:
        world.routes_run.append("/whoami")
        return {"userId": request.state.user.get("userId")}

    return app


async def _call(world: SimpleNamespace, *headers: tuple[str, str]) -> tuple[int, object, dict[str, str]]:
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": "/whoami", "raw_path": b"/whoami", "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver")] + [(name.encode(), value.encode()) for name, value in headers],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    await _app(world)(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], json.loads(body), {k.decode(): v.decode() for k, v in start["headers"]}


def _bearer(token: str) -> tuple[str, str]:
    return ("authorization", f"Bearer {token}")


@pytest.mark.parametrize(("first", "second"), [("t1", "t2"), ("t1", "t1")], ids=["two_values", "same_value_twice"])
async def test_a_request_that_sends_the_authorization_header_twice_is_refused(world, first, second) -> None:
    status, body, headers = await _call(world, _bearer(getattr(world, first)), _bearer(getattr(world, second)))

    assert (status, body) == REFUSED
    assert headers["www-authenticate"] == "Bearer"
    assert world.node_calls == []


async def test_a_request_that_sends_the_relay_header_twice_is_refused(world) -> None:
    status, body, _ = await _call(
        world, _bearer(world.t1), ("x-pipeshub-mcp-relay", "one"), ("x-pipeshub-mcp-relay", "two")
    )

    assert (status, body) == REFUSED
    assert world.node_calls == []


async def test_no_route_runs_for_a_request_with_a_repeated_header(world) -> None:
    await _call(world, _bearer(world.t1), _bearer(world.t2))

    assert world.routes_run == []


async def test_a_refused_request_changes_nothing_for_later_requests(world) -> None:
    await _call(world, _bearer(world.t1), _bearer(world.t2))

    assert (await _call(world, _bearer(world.t1)))[:2] == (200, {"userId": "u1"})
    assert world.node_calls == [world.t1]


async def test_one_header_still_works(world) -> None:
    assert (await _call(world, _bearer(world.t2)))[:2] == (200, {"userId": "u2"})
    assert world.node_calls == [world.t2]


async def test_one_header_with_a_token_node_does_not_know_is_still_refused(world) -> None:
    status, body, _ = await _call(world, _bearer(_sign("u3")))

    assert status == 401
    assert body != REFUSED[1]


async def test_one_header_of_each_kind_still_works(world) -> None:
    assert (await _call(world, _bearer(world.t1), ("x-pipeshub-mcp-relay", "one")))[:2] == (200, {"userId": "u1"})


async def test_an_unrelated_repeated_header_is_answered_as_before(world) -> None:
    status, body, _ = await _call(world, ("accept", "a/b"), _bearer(world.t1), ("accept", "c/d"))

    assert (status, body) == (200, {"userId": "u1"})
