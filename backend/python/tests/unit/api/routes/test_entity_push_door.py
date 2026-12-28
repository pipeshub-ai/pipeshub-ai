"""POST /api/v1/entity/internal/push-door/close: Node switches a returning account on only after a 200 from here."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.middlewares.auth import AUTH_POLICY_ATTR
from app.api.routes.entity import router
from app.config.constants.service import TokenScopes
from app.config.custom_source_stores import CustomSourcesNotSupported
from app.services.cache import invalidation_hooks as hooks

if TYPE_CHECKING:
    from collections.abc import Iterator

PATH = "/api/v1/entity/internal/push-door/close"
CLAIMS = {"orgId": "org-1", "scopes": ["push_door:close"], "token_type": "scoped"}


@pytest.fixture
def world() -> Iterator[SimpleNamespace]:
    order: list[tuple[str, Any]] = []
    graph = SimpleNamespace(close_push_doors=AsyncMock(side_effect=lambda org, ids: order.append(("close", (org, ids))) or 2))
    epochs = SimpleNamespace(bump=AsyncMock(side_effect=lambda keys: order.append(("bump", keys))))
    claims = dict(CLAIMS)
    app = FastAPI()

    @app.middleware("http")
    async def authenticated(request: Request, call_next: Any) -> Any:  # noqa: ANN401
        request.state.user = claims
        return await call_next(request)

    app.include_router(router)
    app.state.graph_provider = graph
    hooks.init_permission_epochs(epochs)
    try:
        yield SimpleNamespace(http=TestClient(app), graph=graph, epochs=epochs, order=order, claims=claims)
    finally:
        hooks.reset_permission_epochs()


def test_closes_the_graph_of_the_tokens_org_then_moves_the_epochs(world: SimpleNamespace) -> None:
    resp = world.http.post(PATH, json={"userIds": ["u1", "u2"]})
    assert (resp.status_code, resp.json()) == (200, {"closed": 2})
    assert world.order == [("close", ("org-1", ["u1", "u2"])), ("bump", ["state:epoch:pe:org-1:u1", "state:epoch:pe:org-1:u2"])]


def test_503_when_the_graph_cannot_be_closed(world: SimpleNamespace) -> None:
    world.graph.close_push_doors.side_effect = ConnectionError("graph")
    assert world.http.post(PATH, json={"userIds": ["u1"]}).status_code == 503
    world.epochs.bump.assert_not_awaited()


def test_503_when_the_epochs_cannot_be_moved(world: SimpleNamespace) -> None:
    world.epochs.bump.side_effect = ConnectionError("redis")
    assert world.http.post(PATH, json={"userIds": ["u1"]}).status_code == 503
    hooks.reset_permission_epochs()
    assert world.http.post(PATH, json={"userIds": ["u1"]}).status_code == 503


@pytest.mark.parametrize("body", [
    {}, {"userIds": []}, {"userIds": "u1"}, {"userIds": [1]}, {"userIds": [""]}, {"userIds": ["a:b"]}, {"userIds": ["u1\n"]},
    {"userIds": ["u"] * 501}, {"userIds": ["u1"], "orgId": "org-2"},
])
def test_refuses_any_other_body(world: SimpleNamespace, body: dict[str, Any]) -> None:
    assert world.http.post(PATH, json=body).status_code == 422
    assert world.order == []


def test_a_token_without_an_org_or_without_the_scope_closes_nothing(world: SimpleNamespace) -> None:
    del world.claims["orgId"]
    assert world.http.post(PATH, json={"userIds": ["u1"]}).status_code == 401
    world.claims.update(orgId="org-1", scopes=["entity:user:write"])
    assert world.http.post(PATH, json={"userIds": ["u1"]}).status_code == 403
    assert world.order == []


def test_only_its_own_service_token_reaches_it() -> None:
    (route,) = [r for r in router.routes if getattr(r, "path", "") == PATH]
    (policy,) = [p for d in route.dependant.dependencies if (p := getattr(d.call, AUTH_POLICY_ATTR, None)) is not None]
    assert (policy.kind, policy.service_scopes) == ("service", frozenset({TokenScopes.PUSH_DOOR_CLOSE.value}))


def test_409_with_the_reason_where_custom_sources_are_not_offered_and_the_saved_verdicts_go(world: SimpleNamespace) -> None:
    world.graph.close_push_doors.side_effect = CustomSourcesNotSupported
    resp = world.http.post(PATH, json={"userIds": ["u1"]})
    assert (resp.status_code, resp.json()) == (409, {"detail": "Custom sources are not supported on ArangoDB yet."})
    assert world.order == [("bump", ["state:epoch:pe:org-1:u1"])]
    # The verdicts that could not be dropped come first: that can be tried again.
    world.epochs.bump.side_effect = ConnectionError("redis")
    assert world.http.post(PATH, json={"userIds": ["u1"]}).status_code == 503
