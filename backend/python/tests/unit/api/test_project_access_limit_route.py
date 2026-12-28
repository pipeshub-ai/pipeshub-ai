"""``POST /internal/project-access/limit``: who may call it, and what a body has to say."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.middlewares.token_policy import AuthTokenType
from app.api.routes import entity

if TYPE_CHECKING:
    from collections.abc import Callable

    from httpx import Response

PATH = "/api/v1/entity/internal/project-access/limit"
SCOPED = {"token_type": AuthTokenType.SCOPED.value}
SERVICE = {**SCOPED, "orgId": "org-1", "scopes": ["principal:erase"]}
BODY = {"collectionId": "kb-1", "users": {"u-1": "OWNER", "u-2": "READER"}, "teams": {"t-1": "READER"}}


@pytest.fixture
def call(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Response]:
    graph = SimpleNamespace(limit_project_files_access=AsyncMock(return_value={"closed": 1, "lowered": 0, "ownersLeft": 0, "owned": True}))
    notify = AsyncMock()
    monkeypatch.setattr(entity, "get_services", AsyncMock(return_value={"graph_provider": graph, "logger": MagicMock()}))
    monkeypatch.setattr(entity, "notify_kb_records_changed", notify)

    def send(body: object = BODY, user: dict | None = SERVICE, raw: bytes | None = None) -> Response:
        app = FastAPI()

        @app.middleware("http")
        async def signed_in(request: Request, call_next: Callable) -> object:
            if user is not None:
                request.state.user = user
            return await call_next(request)

        app.include_router(entity.router)
        return TestClient(app, raise_server_exceptions=False).post(PATH, content=raw if raw is not None else json.dumps(body))

    send.graph = graph.limit_project_files_access
    send.notify = notify
    return send


def test_the_organization_is_the_tokens(call) -> None:
    answer = call()
    assert (answer.status_code, answer.json()) == (200, {"found": True, "closed": 1, "lowered": 0, "ownersLeft": 0, "owned": True})
    call.graph.assert_awaited_once_with("kb-1", "org-1", BODY["users"], BODY["teams"])
    call.notify.assert_awaited_once_with("kb-1", scope_org="org-1")


def test_an_owner_who_is_gone_keeps_a_lower_role_and_no_other_owner_is_kept(call) -> None:
    assert call({**BODY, "ownerGone": True}).status_code == 200
    call.graph.assert_awaited_once_with("kb-1", "org-1", {"u-1": "WRITER", "u-2": "READER"}, BODY["teams"])


def test_nothing_taken_drops_no_cache(call) -> None:
    call.graph.return_value = {"closed": 0, "lowered": 0, "ownersLeft": 0, "owned": True}
    assert call().status_code == 200
    call.notify.assert_not_awaited()


@pytest.mark.parametrize("user", [
    None,
    {"orgId": "org-1", "userId": "u-1", "email": "u-1@example.com"},
    {"orgId": "org-1", "userId": "u-1", "scopes": ["principal:erase"]},
    {**SERVICE, "scopes": ["memory:graph"]},
    {**SERVICE, "scopes": []},
    {**SCOPED, "scopes": ["principal:erase"]},
])
def test_only_a_service_token_with_the_scope_and_an_organization_may_call_it(call, user) -> None:
    assert call(user=user).status_code in (401, 403)
    call.graph.assert_not_awaited()


@pytest.mark.parametrize("body", [
    {k: v for k, v in BODY.items() if k != "users"},
    {k: v for k, v in BODY.items() if k != "teams"},
    {**BODY, "ownerGone": "yes"},
    {**BODY, "users": {"u-2": "READER"}, "ownerGone": True},
    {k: v for k, v in BODY.items() if k != "collectionId"},
    {**BODY, "users": None},
    {**BODY, "users": {}},
    {**BODY, "users": ["u-1"]},
    {**BODY, "users": {"u-1": "READER"}},
    {**BODY, "users": {"u-1": "OWNER", "u-2": "OWNER"}},
    {**BODY, "users": {"u-1": "OWNER", "u-2": "ADMIN"}},
    {**BODY, "teams": None},
    {**BODY, "teams": ["t-1"]},
    {**BODY, "teams": {"t-1": "OWNER"}},
    {**BODY, "orgId": "org-2"},
    [],
])
def test_a_body_that_does_not_say_who_may_open_the_files_is_refused(call, body) -> None:
    assert call(body).status_code == 400
    call.graph.assert_not_awaited()


def test_an_unreadable_body_is_refused(call) -> None:
    assert call(raw=b"{").status_code == 400
    call.graph.assert_not_awaited()


def test_a_collection_the_organization_does_not_have_is_missing(call) -> None:
    call.graph.return_value = None
    answer = call()
    assert (answer.status_code, answer.json()) == (200, {"found": False})
    call.notify.assert_not_awaited()


def test_a_store_that_fails_is_asked_again(call) -> None:
    call.graph.side_effect = RuntimeError("down")
    assert call().status_code == 503
