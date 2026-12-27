"""A websocket connection gets the same credential check as an HTTP request (``AuthenticateWebSockets``).

Connections go in as the raw ASGI scope uvicorn delivers. Tokens are really signed and the real ``authMiddleware`` runs;
only the config store and Node's caller-role lookup are faked (httpx.MockTransport). A refused connection must be
closed before it is accepted: the server then answers the client with HTTP 403.
"""

from __future__ import annotations

import functools
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from starlette.requests import HTTPConnection

# Imported before the fixture swaps httpx.AsyncClient, which SDKs these apps import subclass.
from app import connectors_main, query_main
from app.api.middlewares import auth as auth_module
from app.api.middlewares.auth import authMiddleware
from app.api.middlewares.websocket_auth import AuthenticateWebSockets
from tests.support.edition_defaults import connectors_exact_open_path

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI
    from starlette.types import ASGIApp, Receive, Scope, Send

JWT_SECRET = "session-secret-for-websocket-tests"
SCOPED_SECRET = "scoped-secret-for-websocket-tests"
REFUSED = [{"type": "websocket.close", "code": 1008, "reason": ""}]
ROUTER_NOT_FOUND = [{"type": "websocket.close", "code": 1000, "reason": ""}]


def _sign(user: str) -> str:
    now = int(time.time())
    claims = {"userId": user, "orgId": "o1", "role": "member", "iat": now, "sst": now * 1000, "exp": now + 600}
    return jwt.encode(claims, JWT_SECRET, "HS256")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """A live and an ended session, the config store, Node, and what each was asked."""
    world = SimpleNamespace(
        live=_sign("caller"), ended=_sign("signed-out"), node_calls=[], config_reads=0, store_down=False, node_down=False,
    )

    class Config:
        async def get_config(self, key: str, **kwargs: object) -> object:
            world.config_reads += 1
            if world.store_down:
                raise ConnectionError("store unreachable")
            if "secret" in key.lower():
                return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}
            return None  # the default Node endpoint; no session-ended record

    def node(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        world.node_calls.append(token)
        if world.node_down:
            raise httpx.ConnectError("connection refused", request=request)
        if token == world.live:
            return httpx.Response(200, json={"role": "member"})
        return httpx.Response(401, json={"error": "refused"})

    world.container = SimpleNamespace(logger=lambda: logging.getLogger("test-websocket-auth"), config_service=Config)
    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(node))
    )
    auth_module._session_checks.clear()
    yield world
    auth_module._session_checks.clear()


class _Route:
    """Stands in for the router below the gate: accepts a websocket and records who it saw."""

    def __init__(self) -> None:
        self.seen: list[object] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.seen.append(scope["type"])
        if scope["type"] == "websocket":
            assert (await receive())["type"] == "websocket.connect"
            self.seen.append(getattr(HTTPConnection(scope).state, "user", None))
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.close", "code": 1000})


def _scope(path: str, *headers: tuple[str, str], app: object = None) -> dict[str, Any]:
    raw = [(b"host", b"testserver"), (b"upgrade", b"websocket"), (b"connection", b"upgrade")]
    scope = {
        "type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "ws", "path": path,
        "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": raw + [(name.lower().encode(), value.encode()) for name, value in headers],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80), "subprotocols": [],
    }
    if app is not None:
        scope["app"] = app  # what a bare middleware would otherwise get from Starlette
    return scope


async def _connect(app: ASGIApp, scope: Scope, sent: list[dict] | None = None) -> list[dict]:
    """One connection: the client connects, then leaves once the app stops reading. Returns what the app sent."""
    incoming = [{"type": "websocket.connect"}]
    sent = [] if sent is None else sent

    async def receive() -> dict:
        return incoming.pop(0) if incoming else {"type": "websocket.disconnect", "code": 1000}

    async def send(message: dict) -> None:
        sent.append(message)

    await app(scope, receive, send)
    return sent


def _bearer(token: str) -> tuple[str, str]:
    return ("Authorization", f"Bearer {token}")


async def _through_gate(world: SimpleNamespace, *headers: tuple[str, str], path: str = "/api/v1/live") -> tuple[list, list]:
    route = _Route()
    gate = AuthenticateWebSockets(route, authenticate=authMiddleware, is_open=lambda p: p == "/health")
    sent = await _connect(gate, _scope(path, *headers, app=SimpleNamespace(container=world.container)))
    return sent, route.seen


class TestRefusedBeforeAccept:
    async def test_no_credential(self, world: SimpleNamespace) -> None:
        assert await _through_gate(world) == (REFUSED, [])
        assert world.node_calls == []

    async def test_malformed_token(self, world: SimpleNamespace) -> None:
        assert await _through_gate(world, _bearer("not-a-jwt")) == (REFUSED, [])

    async def test_ended_session(self, world: SimpleNamespace) -> None:
        assert await _through_gate(world, _bearer(world.ended)) == (REFUSED, [])
        assert world.node_calls == [world.ended]

    async def test_node_unreachable(self, world: SimpleNamespace) -> None:
        """The HTTP gate's 503 is a refusal here too: an unconfirmed session is never accepted."""
        world.node_down = True
        assert await _through_gate(world, _bearer(world.live)) == (REFUSED, [])

    async def test_config_store_outage(self, world: SimpleNamespace) -> None:
        world.store_down = True
        assert await _through_gate(world, _bearer(world.live)) == (REFUSED, [])

    async def test_repeated_credential_header(self, world: SimpleNamespace) -> None:
        assert await _through_gate(world, _bearer(world.live), _bearer(world.live)) == (REFUSED, [])
        assert world.node_calls == []


async def test_live_session_is_accepted_as_that_caller(world: SimpleNamespace) -> None:
    sent, seen = await _through_gate(world, _bearer(world.live))
    assert sent[0] == {"type": "websocket.accept"}
    assert seen[0] == "websocket" and seen[1]["userId"] == "caller" and seen[1]["role"] == "member"


async def test_open_path_skips_the_check(world: SimpleNamespace) -> None:
    check = AsyncMock()
    route = _Route()
    sent = await _connect(AuthenticateWebSockets(route, authenticate=check, is_open=lambda p: p == "/health"), _scope("/health"))
    check.assert_not_awaited()
    assert sent[0] == {"type": "websocket.accept"} and route.seen == ["websocket", None]


@pytest.mark.parametrize("scope_type", ["http", "lifespan"])
async def test_other_scopes_pass_through_unchecked(scope_type: str) -> None:
    check = AsyncMock()
    route = _Route()
    scope = {"type": scope_type, "path": "/api/v1/live"}
    await AuthenticateWebSockets(route, authenticate=check, is_open=lambda p: False)(scope, AsyncMock(), AsyncMock())
    check.assert_not_awaited()
    assert route.seen == [scope_type]


async def test_an_unexpected_error_from_the_check_propagates_and_nothing_is_accepted() -> None:
    """Only a refusal (HTTPException) becomes a close; anything else is the server's to answer (it rejects the
    connection with 500)."""
    route = _Route()
    gate = AuthenticateWebSockets(route, authenticate=AsyncMock(side_effect=RuntimeError("boom")), is_open=lambda p: False)
    sent: list[dict] = []
    with pytest.raises(RuntimeError, match="boom"):
        await _connect(gate, _scope("/api/v1/live"), sent)
    assert sent == [] and route.seen == []


class TestServiceWiring:
    """The real query and connectors apps: each gates websockets with its own HTTP open-path rule. Neither app has a
    websocket route, so a connection the gate lets through is closed by the router with 1000."""

    @staticmethod
    async def _connect_to(
        app: FastAPI, path: str, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, *headers: tuple[str, str],
    ) -> list:
        monkeypatch.setattr(app, "container", world.container, raising=False)
        return await _connect(app, _scope(path, *headers))

    @pytest.mark.parametrize("app", [query_main.app, connectors_main.app], ids=["query", "connectors"])
    async def test_a_live_session_reaches_the_router(
        self, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, app: FastAPI,
    ) -> None:
        """A gated path with a live credential is let through: the router answers it, not the gate."""
        sent = await self._connect_to(app, "/api/v1/anything", world, monkeypatch, _bearer(world.live))
        assert sent == ROUTER_NOT_FOUND
        assert world.node_calls == [world.live]

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/api/v1/anything", REFUSED),
            ("/health", ROUTER_NOT_FOUND),
            ("/healthz", ROUTER_NOT_FOUND),  # query's open paths are prefixes, as for HTTP
            ("/api/v1/harness/x", ROUTER_NOT_FOUND),
        ],
    )
    async def test_query(
        self, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, path: str, expected: list,
    ) -> None:
        assert await self._connect_to(query_main.app, path, world, monkeypatch) == expected
        assert (world.config_reads > 0) == (expected == REFUSED), "the check runs only off the open paths"

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/api/v1/anything", REFUSED),
            ("/health", ROUTER_NOT_FOUND),
            (connectors_exact_open_path(), ROUTER_NOT_FOUND),
            ("/health/x", REFUSED),  # connectors' open paths are exact, as for HTTP
        ],
    )
    async def test_connectors(
        self, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, path: str, expected: list,
    ) -> None:
        assert await self._connect_to(connectors_main.app, path, world, monkeypatch) == expected
        assert (world.config_reads > 0) == (expected == REFUSED), "the check runs only off the open paths"
