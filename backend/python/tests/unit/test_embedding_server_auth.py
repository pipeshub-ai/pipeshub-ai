"""The embedding server takes the key its callers derive from SECRET_KEY on every route but /health, before any body."""
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import app.embedding_main as em
from app.modules.reranker.factory import builtin_client
from app.utils.embedding_server_client import (
    EmbeddingServerEmbeddings,
    embedding_server_auth_headers,
)
from app.utils.encryption.secret_key_ring import deployment_embedding_server_key


def _paths() -> list[tuple[str, str]]:
    """Every route the server serves, path parameters filled in."""
    return [
        (method, route.path.replace("{model_name:path}", "BAAI/bge-m3"))
        for route in em.app.routes
        if isinstance(route, APIRoute)
        for method in sorted(route.methods)
    ]


def _status(method: str, path: str, headers: dict[str, str] | None = None) -> int:
    return TestClient(em.app, raise_server_exceptions=False).request(method, path, headers=headers or {}, json={}).status_code


def test_every_route_is_covered_by_this_test() -> None:
    # A new route is refused without the key by the middleware; this list makes its review visible.
    assert {p for _, p in _paths()} >= {
        "/health", "/v1/models", "/prepare-model", "/download-progress/BAAI/bge-m3",
        "/v1/embeddings", "/v1/rerank", "/v1/tokenize",
    }


@pytest.mark.parametrize(("method", "path"), [mp for mp in _paths() if mp[1] != "/health"])
@pytest.mark.parametrize(
    "headers",
    [None, {"Authorization": "Bearer not-needed"}, {"Authorization": "not-needed"}],
    ids=["no-key", "old-placeholder", "not-bearer"],
)
def test_refused_without_the_key(method, path, headers) -> None:
    assert _status(method, path, headers) == 401


@pytest.mark.parametrize(("method", "path"), [mp for mp in _paths() if mp[1] != "/health"])
def test_the_derived_key_is_let_through(method, path) -> None:
    assert _status(method, path, embedding_server_auth_headers()) != 401


def test_health_needs_no_key() -> None:
    assert _status("GET", "/health") != 401


@pytest.mark.asyncio
async def test_a_repeated_header_is_refused() -> None:
    key = embedding_server_auth_headers()["Authorization"].encode()
    inner, send = AsyncMock(), AsyncMock()
    scope = {"type": "http", "path": "/v1/models", "headers": [(b"authorization", key), (b"authorization", key)]}
    await em.ServerKeyMiddleware(inner)(scope, AsyncMock(), send)
    inner.assert_not_awaited()
    assert send.await_args_list[0].args[0]["status"] == 401


@pytest.mark.asyncio
async def test_the_body_is_never_read_when_refused() -> None:
    receive = AsyncMock(return_value={"type": "http.request", "body": b"x" * 10_000_000})
    inner = AsyncMock()
    scope = {"type": "http", "path": "/v1/embeddings", "method": "POST", "headers": []}
    await em.ServerKeyMiddleware(inner)(scope, receive, AsyncMock())
    receive.assert_not_awaited()
    inner.assert_not_awaited()


def test_without_secret_key_every_route_but_health_is_refused() -> None:
    with patch.object(em, "_server_key", return_value=None):
        assert _status("GET", "/v1/models", embedding_server_auth_headers()) == 401
        assert _status("GET", "/health") != 401


def test_the_callers_send_the_derived_key() -> None:
    key = deployment_embedding_server_key()
    assert key and key != "not-needed"
    embeddings = EmbeddingServerEmbeddings(model="BAAI/bge-m3")
    assert embeddings._inner.openai_api_key.get_secret_value() == key
    assert embeddings._query_inner.openai_api_key.get_secret_value() == key
    assert builtin_client("http://localhost:8002/v1/rerank", 5.0).headers["authorization"] == f"Bearer {key}"
