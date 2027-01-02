"""The artifact list, one artifact and its sharing cover every chat: a connected app with a limit is refused there."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app.api.connection_limit import refuse_any_connection_limit
from app.connectors.api.artifacts_router import (
    artifacts_router,
    get_graph_provider,
    get_sharing_service,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

ID, BODY = "/api/v1/artifacts/art-1", {"userIds": ["u2"]}
REFUSED = [
    ("GET", "/api/v1/artifacts", None), ("GET", ID, None), ("GET", f"{ID}/versions", None),
    ("POST", "/api/v1/artifacts/open", {"artifactIds": ["art-1"]}),
    ("GET", f"{ID}/permissions", None), ("POST", f"{ID}/permissions", BODY), ("DELETE", f"{ID}/permissions", BODY),
]


def _client(claims: dict) -> tuple[TestClient, AsyncMock, AsyncMock]:
    app, graph, sharing = FastAPI(), AsyncMock(), AsyncMock()

    @app.middleware("http")
    async def _user(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.user = {"userId": "auth-user", "orgId": "org-1", **claims}
        return await call_next(request)

    app.include_router(artifacts_router)
    app.dependency_overrides[get_graph_provider] = lambda: graph
    app.dependency_overrides[get_sharing_service] = lambda: sharing
    return TestClient(app, raise_server_exceptions=False), graph, sharing


@pytest.mark.parametrize("limit", [{"apps": ["app-1"]}, {}])
@pytest.mark.parametrize(("method", "path", "body"), REFUSED)
def test_a_limited_app_is_refused_before_anything_is_read(method: str, path: str, body: dict | None, limit: dict) -> None:
    client, graph, sharing = _client({"knowledgeLimit": limit})
    assert client.request(method, path, json=body).status_code == 403
    assert not graph.mock_calls
    assert not sharing.mock_calls


@pytest.mark.parametrize(("method", "path", "body"), REFUSED)
def test_an_app_without_a_limit_is_served_as_before(method: str, path: str, body: dict | None) -> None:
    client, graph, sharing = _client({})
    client.request(method, path, json=body)
    assert graph.mock_calls or sharing.mock_calls


def test_what_the_api_calls_for_a_deleted_or_forked_chat_stays_open() -> None:
    held = {
        (method, route.path)
        for route in artifacts_router.routes
        for method in route.methods
        if refuse_any_connection_limit in [d.dependency for d in route.dependencies]
    }
    every = {(method, route.path) for route in artifacts_router.routes for method in route.methods}
    assert every - held == {
        ("DELETE", "/api/v1/artifacts/conversations/{conversation_id}"),
        ("DELETE", "/api/v1/artifacts/{artifact_id}"),
        ("POST", "/api/v1/artifacts/copy"),
    }
