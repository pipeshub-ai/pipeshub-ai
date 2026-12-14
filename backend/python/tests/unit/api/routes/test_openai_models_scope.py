"""The query service's model list checks the token the way the Node app does: an OAuth or personal token needs
``config:read``, a service token is not accepted, and a signed-in session passes."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

import app.edition_config  # noqa: F401 - the routers load cleanly only after this
from app.api.routes import openai_models

ORG, USER = "org-1", "user-1"
SESSION = {"orgId": ORG, "userId": USER}
WITH_CONFIG_READ = {**SESSION, "isOAuth": True, "oauthScopes": ["config:read"]}
WITHOUT_CONFIG_READ = {**SESSION, "isOAuth": True, "oauthScopes": ["kb:read", "conversation:chat"]}
SERVICE_TOKEN = {**SESSION, "token_type": "scoped", "scopes": ["conversation:create"]}

PATHS = ["/v1/models", "/api/v1/models", "/v1/models/gpt-x", "/api/v1/models/gpt-x"]


class _Config:
    async def get_config(self, *_a: object, **_k: object) -> dict:
        return {}


def _client(user: dict) -> TestClient:
    app = FastAPI()
    app.container = SimpleNamespace(config_service=_Config)

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = user
        return await call_next(request)

    # Mounted twice, as query_main does.
    app.include_router(openai_models.router, prefix="/v1")
    app.include_router(openai_models.router, prefix="/api/v1")
    return TestClient(app)


def _reached_the_list(res: object, path: str) -> bool:
    # The list answers 200; one unknown id answers the OpenAI not-found body (the handler ran).
    if path.endswith("/models"):
        return res.status_code == 200 and res.json()["object"] == "list"
    return res.status_code == 404 and "error" in res.json()


@pytest.mark.parametrize("path", PATHS)
def test_a_token_without_config_read_is_refused(path: str) -> None:
    res = _client(WITHOUT_CONFIG_READ).get(path)
    assert res.status_code == 403, res.text
    assert "config:read" in res.json()["detail"]


@pytest.mark.parametrize("path", PATHS)
def test_a_service_token_is_refused(path: str) -> None:
    res = _client(SERVICE_TOKEN).get(path)
    assert res.status_code == 403, res.text


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("user", [WITH_CONFIG_READ, SESSION], ids=["config_read_token", "session"])
def test_a_token_with_config_read_and_a_session_are_allowed(path: str, user: dict) -> None:
    res = _client(user).get(path)
    assert _reached_the_list(res, path), res.text
