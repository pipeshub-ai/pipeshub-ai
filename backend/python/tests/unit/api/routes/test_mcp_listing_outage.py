"""A config store that cannot list the MCP servers is a 503 on every route that lists them, never a crash 500.

The real ``mcp_servers.router`` behind ``install_request_logging``. ``/instances`` already answers the listing's
``MCPInstancesUnavailable`` with ``_visible_instances``' 503 (``test_errux_mcp_listing.py``); ``/popular`` and ``/logos``
let it escape to the crash path's 500.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.middlewares.request_log import install_request_logging
from app.api.routes import mcp_servers
from tests.support.bound_org import bound_like_auth
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from fastapi.responses import Response

ORG = "65f0a1b2c3d4e5f6a7b8c9d0"
USER = "65f0a1b2c3d4e5f6a7b8c9d1"
BASE = "/api/v1/mcp-servers"
LISTING_ROUTES = [f"{BASE}/popular", f"{BASE}/logos"]
UNAVAILABLE = {"detail": {"reasonCode": "mcp_instances_unavailable",
                          "message": "MCP servers can't be reached right now. Try again later."}}


class _Store(FakeConfigService):
    """A config store whose listing fails with ``error``."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    async def list_keys_in_directory(self, prefix: str) -> list[str]:
        raise self.error


def _app(config_service: FakeConfigService) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.user = {"userId": USER, "orgId": ORG}
        with bound_like_auth(request.state.user):
            return await call_next(request)

    install_request_logging(app)
    app.include_router(mcp_servers.router)
    app.state.config_service = config_service
    app.state.mcp_registry = MagicMock()
    return app


@pytest.fixture(autouse=True)
def _mcp_enabled() -> Iterator[None]:
    with patch("app.agents.mcp.service.is_mcp_enabled", new=AsyncMock(return_value=True)):
        yield


async def _get(app: FastAPI, path: str) -> httpx.Response:
    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.get(path)

    return await asyncio.create_task(call())


@pytest.mark.parametrize("error", [ConnectionError("etcd down"), TimeoutError("etcd timed out")], ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("path", LISTING_ROUTES)
async def test_a_store_that_cannot_list_the_servers_answers_503(path: str, error: Exception) -> None:
    response = await _get(_app(_Store(error)), path)
    assert (response.status_code, response.json()) == (503, UNAVAILABLE)
    assert "etcd" not in response.text


@pytest.mark.parametrize("path", LISTING_ROUTES)
async def test_a_bug_in_the_listing_stays_a_500(path: str) -> None:
    with patch.object(mcp_servers, "resolve_mcp_instances_with_inheritance", new=AsyncMock(side_effect=KeyError("orgId"))):
        response = await _get(_app(FakeConfigService()), path)
    assert response.status_code == 500


@pytest.mark.parametrize(("path", "body"), [(f"{BASE}/popular", {"servers": []}), (f"{BASE}/logos", {"logos": {}})])
async def test_an_empty_store_still_answers_an_empty_list(path: str, body: dict[str, Any]) -> None:
    response = await _get(_app(FakeConfigService()), path)
    assert (response.status_code, response.json()) == (200, body)
