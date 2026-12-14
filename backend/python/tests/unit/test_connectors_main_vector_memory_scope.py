"""The connectors service's vector memory report checks the token the way the Node app does: an OAuth or personal
token needs ``config:read`` on top of the admin check the route already makes.

It serves the route object ``connectors_main`` declares, so the dependencies on its decorator run.
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

PATH = "/health/vector-db/memory"
REPORT = {"status": "ok", "neededBytes": 1}
ADMIN = {"orgId": "org-1", "userId": "admin-1", "role": "admin"}


@pytest.fixture(autouse=True)
def _no_container():  # noqa: ANN202
    # connectors_main's app-level dependency starts the whole container; the route's own checks are what is tested.
    # FastAPI reads overrides from the app that declared the route.
    from app import connectors_main

    with patch.dict(connectors_main.app.dependency_overrides, {connectors_main.get_initialized_container: lambda: None}):
        yield


def _client(user: dict) -> TestClient:
    from app import connectors_main

    (route,) = [r for r in connectors_main.app.routes if isinstance(r, APIRoute) and r.path == PATH]
    app = FastAPI()
    app.router.routes.append(route)
    app.state._vector_db_memory_report = (time.monotonic(), REPORT)  # a fresh cached report: no store is read

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = user
        return await call_next(request)

    return TestClient(app)


def test_an_admin_token_without_config_read_is_refused() -> None:
    res = _client({**ADMIN, "isOAuth": True, "oauthScopes": ["kb:read"]}).get(PATH)
    assert res.status_code == 403, res.text
    assert "config:read" in res.json()["detail"]


@pytest.mark.parametrize("user", [
    {**ADMIN, "isOAuth": True, "oauthScopes": ["config:read"]},
    ADMIN,  # a signed-in session is not scope-checked
], ids=["config_read_token", "session"])
def test_an_admin_with_config_read_or_a_session_gets_the_report(user: dict) -> None:
    res = _client(user).get(PATH)
    assert res.status_code == 200, res.text
    assert res.json() == REPORT


@pytest.mark.parametrize("user", [
    {**ADMIN, "role": "member", "isOAuth": True, "oauthScopes": ["config:read"]},
    {**ADMIN, "role": "member"},
    # The auth middleware gives every service token the member role (_normalize_scoped_payload).
    {**ADMIN, "role": "member", "token_type": "scoped", "scopes": ["conversation:create"]},
], ids=["member_token", "member_session", "service_token"])
def test_non_admins_and_service_tokens_stay_refused(user: dict) -> None:
    assert _client(user).get(PATH).status_code == 403


def test_a_service_token_is_refused_by_the_scope_check_whatever_its_role() -> None:
    res = _client({**ADMIN, "token_type": "scoped", "scopes": ["conversation:create"]}).get(PATH)
    assert res.status_code == 403, res.text
    assert res.json()["detail"] == "This route does not accept service tokens"
