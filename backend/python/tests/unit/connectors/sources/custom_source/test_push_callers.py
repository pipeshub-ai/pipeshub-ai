"""Every kind of caller on every push route, through the connectors app with the real authentication and the real
binding. Only the push client bound to a live source gets further than the binding."""

from __future__ import annotations

from unittest.mock import AsyncMock

import jwt
import pytest
from starlette.requests import Request

from app import connectors_main, edition_services
from app.api.middlewares import auth as auth_module
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.middlewares.ingest_scope import INGEST_SCOPE
from app.connectors.sources.custom_source import router
from tests.unit.connectors.sources.custom_source.test_router import (
    ORG,
    OTHER_ORG,
    REAL_BIND,
    SECRET,
    World,
    world,
)

__all__ = ["world"]  # the fixture

BOUND, SIBLING, FOREIGN = "ingest-bound", "ingest-sibling", "ingest-foreign"
ROUTES = sorted(
    (method, route.path.removeprefix("/api/v1/connectors/{connectorId}/ingest"))
    for route in router.ingest_router.routes
    for method in route.methods
)


def token(client: str = BOUND, *, org: str = ORG, scope: str = INGEST_SCOPE, user: str | None = None,
          **claims: object) -> str:
    body = {"userId": user or client, "client_id": client, "orgId": org, "tokenType": "oauth",
            "iss": "https://issuer.invalid", "scope": scope, "exp": 4_000_000_000, **claims}
    return jwt.encode(body, SECRET, algorithm="HS256")


def session(role: str) -> str:
    return jwt.encode({"userId": "u1", "orgId": ORG, "email": "u1@acme.com", "role": role,
                       "iat": 1_700_000_000, "sst": 1_700_000_000_000, "exp": 4_000_000_000}, SECRET, algorithm="HS256")


SERVICE = jwt.encode({"orgId": ORG, "scopes": [INGEST_SCOPE], "exp": 4_000_000_000},
                     SECRET[::-1], algorithm="HS256")
# One that authentication accepts, for another route; it also claims to be the bound client.
SERVICE_OF_ANOTHER_ROUTE = jwt.encode(
    {"orgId": ORG, "scopes": ["fetch:config"], "exp": 4_000_000_000, "client_id": BOUND, "isOAuth": True,
     "oauthScopes": [INGEST_SCOPE], "oauthClientId": BOUND, "principalKind": "app"},
    SECRET[::-1], algorithm="HS256")

# name -> (bearer token, status, reasonCode)
CALLERS = {
    "nobody": ("", 401, None),
    "member-session": (session("member"), 403, "wrong_credential"),
    "admin-session": (session("admin"), 403, "wrong_credential"),
    "service-token": (SERVICE, 401, None),  # no push route takes any service token
    "service-token-of-another-route": (SERVICE_OF_ANOTHER_ROUTE, 403, None),
    "personal-token": (token("pat-" + ORG, user="u1"), 403, "wrong_credential"),
    "ordinary-app": (token("cli-1"), 403, "wrong_credential"),
    "person-through-push-client": (token(user="u1"), 403, "wrong_credential"),
    "other-scope": (token(scope="connector:write"), 403, "wrong_credential"),
    "scope-and-more": (token(scope=f"{INGEST_SCOPE} connector:write"), 403, "wrong_credential"),
    "client-of-another-source": (token(SIBLING), 404, "not_found"),
    "client-of-another-org": (token(FOREIGN, org=OTHER_ORG), 404, "not_found"),
    "bound-client-naming-another-org": (token(org=OTHER_ORG), 404, "not_found"),
}


@pytest.fixture
def bound(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """The fake binding of ``world`` replaced by the real one, over a source holding one credential."""
    monkeypatch.setattr(router.credentials, "bind", REAL_BIND)
    base = {"type": "Custom Source", "ingestMode": "push", "isActive": True}
    world.graph.apps = [
        {**world.graph.apps[0], **base, "orgId": ORG, "ingestCredentials": [BOUND]},
        {**base, "id": "conn-sibling", "orgId": ORG, "ingestCredentials": [SIBLING]},
        {**base, "id": "conn-foreign", "orgId": OTHER_ORG, "ingestCredentials": [FOREIGN]},
    ]

    async def get_document(key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        assert raise_on_error
        if collection == "organizations":
            return {"id": key, "isActive": True}
        return next((dict(a) for a in world.graph.apps if a["id"] == key), None)

    world.graph.get_document = get_document
    return world


async def call(world: World, method: str, path: str, bearer: str) -> tuple[int, str | None, bytes]:
    response = await world.send(method, path, auth=bearer, body={} if method != "GET" else None)
    try:
        reason = response.json()["detail"]["reasonCode"]
    except Exception:
        reason = None
    return response.status_code, reason, response.content


def body_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Filled when anything from authentication inwards asks for the body, more than once for one read: authentication
    passes the request on through a stream of its own. Not measured at the sender, where the request log reads ahead."""
    read: list[str] = []
    stream = Request.stream

    def recorded(request: Request) -> object:
        read.append("body")
        return stream(request)

    monkeypatch.setattr(Request, "stream", recorded)
    return read


def test_there_are_push_routes_to_walk() -> None:
    assert len(ROUTES) >= 8


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize(("method", "path"), ROUTES, ids=[f"{m} {p or '/'}" for m, p in ROUTES])
async def test_no_other_caller_gets_past_the_binding(
    bound: World, monkeypatch: pytest.MonkeyPatch, method: str, path: str, caller: str,
) -> None:
    bearer, status, reason = CALLERS[caller]
    read = body_reads(monkeypatch)

    answered, code, _ = await call(bound, method, path, bearer)

    assert answered == status
    if reason:
        assert code == reason
    assert read == [] and bound.writer.calls == [] and bound.graph.stats_calls == 0


def without(bound: World, monkeypatch: pytest.MonkeyPatch, *checks: str) -> None:
    if "binding" in checks:
        monkeypatch.setattr(router.credentials, "bind", bound.bind)  # lets everybody through
    if "route" in checks:
        monkeypatch.setitem(connectors_main.app.dependency_overrides, auth_module.deny_service_tokens, lambda: None)


@pytest.mark.parametrize(("off", "reason"), [("binding", None), ("route", "wrong_credential")])
@pytest.mark.parametrize(("method", "path"), ROUTES, ids=[f"{m} {p or '/'}" for m, p in ROUTES])
async def test_the_route_and_the_binding_each_refuse_a_service_token_alone(
    bound: World, monkeypatch: pytest.MonkeyPatch, method: str, path: str, off: str, reason: str | None,
) -> None:
    """Before the store or the body is read."""
    without(bound, monkeypatch, off)
    read = body_reads(monkeypatch)

    async def store(*_: object, **__: object) -> None:
        read.append("store")

    for name in ("get_document", "get_nodes_by_field_in", "get_documents_paginated", "count_connector_records_by_status"):
        monkeypatch.setattr(bound.graph, name, store)

    response = await bound.send(method, path, auth=SERVICE_OF_ANOTHER_ROUTE, content=b"{}")

    assert response.status_code == 403
    detail = response.json()["detail"]
    assert (detail["reasonCode"] if isinstance(detail, dict) else None) == reason
    assert read == [] and bound.bound == [] and bound.writer.calls == []


async def test_nothing_else_refuses_a_service_token(bound: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control of the test above: with both checks off the same token gets an answer, and its body is read."""
    without(bound, monkeypatch, "route", "binding")
    read = body_reads(monkeypatch)

    assert (await call(bound, "GET", "", SERVICE_OF_ANOTHER_ROUTE))[0] == 200
    assert read == []
    await call(bound, "POST", "/items", SERVICE_OF_ANOTHER_ROUTE)
    assert read


@pytest.mark.parametrize(("method", "path"), ROUTES, ids=[f"{m} {p or '/'}" for m, p in ROUTES])
async def test_the_bound_client_gets_past_it(bound: World, method: str, path: str) -> None:
    status, reason, _ = await call(bound, method, path, token())

    if path.startswith("/sessions"):
        # Full sync is a capability an installation may or may not offer.
        offered = "fullSync" in await edition_services.custom_source_edition().capabilities("org-1")
        assert status not in (401, 403)
        assert ((status, reason) == (404, "not_offered")) is not offered
    else:
        assert status not in (401, 403, 404)


@pytest.mark.parametrize(("method", "path"), ROUTES, ids=[f"{m} {p or '/'}" for m, p in ROUTES])
async def test_a_credential_node_no_longer_accepts_is_refused_at_once(
    bound: World, monkeypatch: pytest.MonkeyPatch, method: str, path: str,
) -> None:
    monkeypatch.setattr(auth_module, "fetch_caller_role",
                        AsyncMock(return_value=CallerRole(CallerRoleStatus.REJECTED, "member")))

    assert (await call(bound, method, path, token()))[0] == 401


async def test_a_source_that_is_not_there_answers_like_one_of_somebody_else(bound: World) -> None:
    foreign = await call(bound, "GET", "", token(SIBLING))
    bound.graph.apps = bound.graph.apps[1:]
    missing = await call(bound, "GET", "", token())

    assert foreign == missing
    assert foreign[:2] == (404, "not_found")
