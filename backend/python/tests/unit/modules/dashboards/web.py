"""The dashboard routes over HTTP, signed in as the reference's people. Two ``Service`` over one ``Leases`` are two
processes of the service."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

import app.edition_config  # noqa: F401 - loads the edition's seams before a router, as the service does
from app.api.routes import dashboard_tiles as route
from tests.support.bound_org import bound_like_auth
from tests.unit.modules.dashboards import served
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    import pytest

BASE = "/api/v1/dashboard-tiles"


class _SignedIn:
    """Puts ``claims`` where the auth middleware puts a checked token's."""

    def __init__(self, app: Callable[..., Awaitable[None]], who: Callable[[str], dict[str, Any]]) -> None:
        self.app, self.who = app, who

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:  # noqa: ANN401
        if scope["type"] != "http":
            return
        claims = self.who(dict(scope["headers"]).get(b"x-as", b"").decode())
        scope.setdefault("state", {})["user"] = claims
        with bound_like_auth(claims):
            await self.app(scope, receive, send)


class Service:
    def __init__(self, store: served.Store, *, settings: Any = None, **claims: Any) -> None:  # noqa: ANN401
        self.store = store
        self.app = FastAPI()
        self.app.include_router(route.router, prefix="/api/v1")
        self.app.add_middleware(_SignedIn, who=lambda who: {"orgId": w.ORG, "userId": who or w.ADMIN, **claims})
        self.app.container = SimpleNamespace(
            graph_provider=AsyncMock(return_value=store), config_service=lambda: settings or served.config(include_demo=False))

    async def post(self, path: str, body: Any = None, who: str = w.ADMIN, **said: Any) -> httpx.Response:  # noqa: ANN401
        async with httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url="http://test") as client:
            return await client.post(f"{BASE}/{path}", headers={"x-as": who}, **(said or {"json": body}))


@contextlib.contextmanager
def web(monkeypatch: pytest.MonkeyPatch) -> Iterator[served.Leases]:
    """``served.serving`` with the shared store of the limits behind every ``Service`` made inside."""
    leases = served.Leases()
    monkeypatch.setattr(route.MessagingFactory, "create_lease_manager", lambda *_: leases)
    monkeypatch.setattr(route.MessagingUtils, "_get_redis_config", AsyncMock())
    with served.serving(monkeypatch):
        yield leases
