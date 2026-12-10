"""The data explorer routes: who may call them, the explorer session, no-store, failures that are never an empty graph, and the audit line."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app.api.routes import data_explorer as routes
from app.core.org_context import OrgContext, bind
from app.modules.data_explorer import settings
from tests.unit.modules.data_explorer.fakes import FakeGraph, world

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG, ADMIN = "org-1", "admin-1"
NO_STORE = "private, no-store"


class _Config:
    async def get_config(self, *_a: object, **_k: object) -> dict:
        return {"jwtSecret": "test-jwt-secret"}


class _Container:
    def __init__(self, graph: FakeGraph) -> None:
        self.graph = graph

    def config_service(self) -> _Config:
        return _Config()

    async def graph_provider(self) -> FakeGraph:
        return self.graph


def client(graph: FakeGraph, user: dict | None = None) -> TestClient:
    app = FastAPI()
    app.container = _Container(graph)
    who = user or {"orgId": ORG, "userId": ADMIN}

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = who
        with bind(OrgContext(who.get("orgId") or ORG, who.get("userId"), "user", "jwt", "t")):
            return await call_next(request)

    app.include_router(routes.router, prefix="/api/v1")
    return TestClient(app)


@contextmanager
def admins(*ids: str) -> Iterator[None]:
    async def is_admin(user_id: str, *_a: object, **_k: object) -> bool:
        return user_id in ids
    # The edition's gate (``check_data_explorer_access``); this build's is the org-admin check.
    with patch("app.edition_config.check_data_explorer_access", new=AsyncMock(side_effect=is_admin)):
        yield


def start(c: TestClient, reason: str = "debugging") -> str:
    res = c.post("/api/v1/data-explorer/session", json={"reason": reason})
    assert res.status_code == 200, res.text
    return res.json()["token"]


def read(c: TestClient, path: str, body: dict, token: str | None) -> object:
    return c.post(f"/api/v1/data-explorer/graph/{path}", json=body, headers={routes.SESSION_HEADER: token} if token else {})


@pytest.mark.parametrize(("user", "admin", "status"), [
    ({"orgId": ORG, "userId": ADMIN}, True, 200),                                                                    # dashboard session
    ({"orgId": ORG, "userId": ADMIN, "isOAuth": True, "oauthScopes": ["data_explorer:read"]}, True, 200),
    ({"orgId": ORG, "userId": ADMIN, "isOAuth": True, "oauthScopes": ["config:read", "kb:read", "code:read"]}, True, 403),
    ({"orgId": ORG, "userId": "member"}, False, 403),                                                                # not an admin
    ({"orgId": ORG, "userId": "member", "isOAuth": True, "oauthScopes": ["data_explorer:read"]}, False, 403),
    ({"orgId": ORG, "userId": ADMIN, "token_type": "scoped", "scopes": ["conversation:create"]}, True, 403),        # service token
])
def test_only_admins_with_the_scope_get_in(user: dict, admin: bool, status: int) -> None:
    with admins(ADMIN):
        res = client(world(), user).get("/api/v1/data-explorer/status")
    assert res.status_code == status, res.text


def test_an_edition_that_refuses_an_admin_is_obeyed() -> None:
    # An edition may let fewer admins in than the org's (for example only those of one org); the routes ask it, not the role.
    with patch("app.edition_config.check_data_explorer_access", new=AsyncMock(return_value=False)):
        res = client(world(), {"orgId": ORG, "userId": ADMIN}).get("/api/v1/data-explorer/status")
    assert res.status_code == 403, res.text


def test_status_says_what_the_limits_are() -> None:
    with admins(ADMIN):
        body = client(world()).get("/api/v1/data-explorer/status").json()
    assert body["enabled"] is True and body["reasons"] == list(settings.REASONS)
    assert body["limits"] == {"countCap": settings.COUNT_CAP, "searchMax": settings.SEARCH_MAX, "neighboursMax": settings.NEIGHBOURS_MAX}


@pytest.mark.parametrize("path,body", [
    ("schema", {}),
    ("search", {"collection": "users"}),
    ("node", {"collection": "records", "id": "r1"}),
    ("expand", {"collection": "records", "id": "r1", "edgeCollection": "permission", "direction": "in"}),
])
def test_every_read_needs_a_session_of_this_user(path: str, body: dict) -> None:
    graph = world()
    with admins(ADMIN, "admin-2"):
        c = client(graph)
        assert read(c, path, body, None).status_code == 412
        assert read(c, path, body, "forged.token").status_code == 412
        other = start(client(graph, {"orgId": ORG, "userId": "admin-2"}))
        assert read(c, path, body, other).status_code == 412              # another admin's session
        res = read(c, path, body, start(c))
    assert res.status_code == 200, res.text
    assert res.headers["cache-control"] == NO_STORE


def test_a_refused_session_reads_nothing() -> None:
    graph = world()
    with admins(ADMIN):
        read(client(graph), "schema", {}, None)
    assert graph.calls == []


def test_the_session_is_capped_by_the_operator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(settings.SESSION_MAX_ENV, "10")
    with admins(ADMIN):
        res = client(world()).post("/api/v1/data-explorer/session", json={"reason": "incident", "minutes": 240})
    assert res.status_code == 200
    import time
    assert res.json()["expiresAt"] <= (time.time() + 10 * 60 + 2) * 1000


@pytest.mark.parametrize(("path", "body"), [
    ("search", {"collection": "users; DROP"}),
    ("search", {"collection": "users", "limit": settings.SEARCH_MAX + 1}),
    ("search", {"collection": "users", "filter": {"field": "a.b", "value": "x"}}),
    ("search", {"collection": "users", "filter": {"field": "name", "op": "regex", "value": "x"}}),
    ("search", {"collection": "users", "extra": 1}),
    ("expand", {"collection": "records", "id": "r1", "edgeCollection": "permission", "direction": "sideways"}),
    ("expand", {"collection": "records", "id": "r1", "edgeCollection": "permission", "direction": "in", "limit": settings.NEIGHBOURS_MAX + 1}),
    ("node", {"collection": "records", "id": ""}),
])
def test_bad_bodies_are_refused_before_any_read(path: str, body: dict) -> None:
    graph = world()
    with admins(ADMIN):
        c = client(graph)
        res = read(c, path, body, start(c))
    assert res.status_code == 422
    assert graph.calls == []


def test_a_bad_cursor_is_a_400_and_a_missing_node_a_404() -> None:
    with admins(ADMIN):
        c = client(world())
        token = start(c)
        assert read(c, "search", {"collection": "users", "cursor": "!!"}, token).status_code == 400
        res = read(c, "node", {"collection": "records", "id": "nope"}, token)
    assert res.status_code == 404 and res.headers["cache-control"] == NO_STORE


def test_a_search_on_a_secret_field_is_a_400_and_reads_nothing() -> None:
    graph = world()
    with admins(ADMIN):
        c = client(graph)
        token = start(c)
        res = read(c, "search", {"collection": "users", "filter": {"field": "accessToken", "op": "prefix", "value": "a"}}, token)
    assert res.status_code == 400 and "secret" in res.json()["detail"]
    assert graph.calls == []


def test_a_store_failure_is_a_503_never_an_empty_graph(caplog: pytest.LogCaptureFixture) -> None:
    graph = world()
    graph.fail = RuntimeError("connection to db at 10.0.0.5 failed reading users/secret-id")
    with admins(ADMIN), caplog.at_level(logging.DEBUG):
        c = client(graph)
        res = read(c, "schema", {}, start(c))
    assert res.status_code == 503 and res.json() == {"detail": routes.UNAVAILABLE}
    assert "secret-id" not in caplog.text and "10.0.0.5" not in caplog.text


def test_audit_lines_name_the_reason_and_never_the_search_text(caplog: pytest.LogCaptureFixture) -> None:
    with admins(ADMIN), caplog.at_level(logging.INFO, logger=routes.logger.name):
        c = client(world())
        token = start(c, "incident")
        read(c, "search", {"collection": "users", "filter": {"field": "email", "value": "alice@example.com"}}, token)
    started = [r for r in caplog.records if r.getMessage() == "data_explorer.session.start"]
    reads = [r for r in caplog.records if r.getMessage() == "data_explorer.read"]
    assert len(started) == 1 and started[0].reason == "incident" and started[0].user_id == ADMIN
    assert len(reads) == 1 and reads[0].operation == "graph.search" and reads[0].session_id == started[0].session_id
    assert reads[0].filter_field == "email"
    assert "alice@example.com" not in caplog.text


@pytest.mark.parametrize(("value", "on"), [("", False), ("false", False), ("0", False), ("true", True), ("1", True), (" ON ", True)])
def test_the_switch(monkeypatch: pytest.MonkeyPatch, value: str, on: bool) -> None:
    monkeypatch.setenv(settings.ENABLED_ENV, value)
    assert settings.enabled() is on
