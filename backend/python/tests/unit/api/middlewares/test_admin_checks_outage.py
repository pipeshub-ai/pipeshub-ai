"""Admin checks made after sign-in answer the sign-in 503 when Node gives no answer about the caller's role.

The route helpers that ask Node themselves (API actions, demo data, MCP servers, skills, the agent's service-account
binding) wrap the answer in ``confirmed_role``: no answer is "try again", never "Only administrators can ...". A token
Node refuses is still each site's own refusal.

HTTP level: the real ``authMiddleware`` and each site's real helper, the real ``fetch_caller_role``, Node faked at the
httpx transport. The first request warms the 30 s session cache, then Node blips, so the blip reaches the site only.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import httpx
import jwt
import pytest
from fastapi import Depends, FastAPI, HTTPException, Request

from app import edition_config  # noqa: F401  must load before the route modules
from app.api.middlewares import auth as auth_module
from app.api.middlewares.auth import AuthRejected, authMiddleware, confirmed_role
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

JWT_SECRET = "session-secret-for-admin-check-tests-01"
SCOPED_SECRET = "scoped-secret-for-admin-check-tests-012"
NODE = "http://node.admin-checks.test"
SIGN_IN_503 = "We couldn't confirm your sign-in just now. Please try again in a few seconds."
BINDING_REFUSED = "Only an administrator can choose the service account an agent searches as."
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _token(role: str) -> str:
    now = int(time.time())
    claims = {"iat": now, "exp": now + 600, "sst": now * 1000, "userId": "u1", "orgId": "o1", "role": role}
    return jwt.encode(claims, JWT_SECRET, "HS256")


class _Config:
    async def get_config(self, key: str, **kwargs: object) -> object:
        if key == auth_module.REPLAY_STATE_KEY:  # Node's session-end records are complete: its answers may be reused
            return {"state": "done", "at": 1, "instance": "node-1"}
        if key.startswith(auth_module.SESSION_ENDED_PREFIX):
            return None
        return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET, "nodejs": {"endpoint": NODE}}


class _Node:
    def __init__(self) -> None:
        self.answer: Callable[[httpx.Request], httpx.Response] = lambda _r: httpx.Response(200, json={"role": "admin"})
        self.calls = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return self.answer(request)


@pytest.fixture
def node() -> Iterator[_Node]:
    fake = _Node()
    transport = httpx.MockTransport(fake.handle)

    def client(**kwargs: object) -> httpx.AsyncClient:
        return _REAL_ASYNC_CLIENT(transport=transport, timeout=kwargs.get("timeout"))

    auth_module._session_checks.clear()
    with patch("app.api.middlewares.caller_role.httpx.AsyncClient", side_effect=client):
        yield fake
    auth_module._session_checks.clear()


# --- the sites: each runs the real helper; a helper that answers a bool is refused here as its route does -----------


async def _api_toolsets(request: Request) -> None:
    from app.api.routes.api_toolsets import _require_admin

    await _require_admin(request, "add API actions")


async def _demo_data(request: Request) -> None:
    from app.modules.demo_data.router import DemoDataWorkspace, set_demo_data_workspace

    await set_demo_data_workspace(request, DemoDataWorkspace(enabled=False))


async def _mcp_gate(request: Request) -> None:
    from app.api.routes.mcp_servers import _check_user_is_admin

    if not await _check_user_is_admin("u1", request, request.app.state.config_service):
        raise HTTPException(status_code=403, detail="Only administrators can list MCP server instances.")


async def _skills(request: Request) -> None:
    from app.api.routes.skills import _is_admin

    if not await _is_admin(request):
        raise HTTPException(status_code=403, detail="Only an organization admin can list every skill.")


async def _agent_binding(request: Request) -> None:
    from app.api.routes.agent import _only_an_administrator_may_bind

    await _only_an_administrator_may_bind(request, request.app.state.config_service)


SITES: dict[str, Callable[[Request], Awaitable[None]]] = {
    "api_toolsets._require_admin": _api_toolsets,
    "demo_data.set_demo_data_workspace": _demo_data,
    "mcp_servers._check_user_is_admin": _mcp_gate,
    "skills._is_admin": _skills,
    "agent._only_an_administrator_may_bind": _agent_binding,
}
# The demo route reads the graph after its check, which these tests do not fake.
REFUSE_BEFORE_ANY_WORK = [site for site in SITES if not site.startswith("demo_data")]


def _app(site: Callable[[Request], Awaitable[None]]) -> FastAPI:
    app = FastAPI()
    config = _Config()
    app.container = SimpleNamespace(logger=lambda: MagicMock(), config_service=lambda: config)  # type: ignore[attr-defined]
    app.state.config_service = config

    @app.post("/site", dependencies=[Depends(authMiddleware)])
    async def run(request: Request) -> dict[str, bool]:
        await site(request)
        return {"ok": True}

    return app


async def _post(app: FastAPI, token: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://python.test") as client:
        return await client.post("/site", headers={"Authorization": f"Bearer {token}"})


def _connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("node is down", request=request)


OUTAGES = {
    "connect_error": _connect_error,
    "node_503": lambda _r: httpx.Response(503, json={"error": "down"}),
    "node_429": lambda _r: httpx.Response(429, json={"error": "slow down"}),
}


@pytest.mark.parametrize("outage", list(OUTAGES.values()), ids=list(OUTAGES))
@pytest.mark.parametrize("site", list(SITES), ids=list(SITES))
async def test_admin_whose_role_node_cannot_confirm_gets_the_sign_in_503(node: _Node, site: str, outage) -> None:
    app = _app(SITES[site])
    token = _token("admin")
    await _post(app, token)  # warms the 30 s session cache (the demo route may fail later on; the cache is what counts)
    node.answer = outage
    before = node.calls

    response = await _post(app, token)

    assert node.calls == before + 1  # the session check was cached: the blip reached the site's own lookup only
    assert (response.status_code, response.json()["detail"], response.headers.get("retry-after")) == (
        503, SIGN_IN_503, "5",
    )


@pytest.mark.parametrize("site", list(SITES), ids=list(SITES))
async def test_member_is_still_refused_403(node: _Node, site: str) -> None:
    node.answer = lambda _r: httpx.Response(200, json={"role": "member"})

    response = await _post(_app(SITES[site]), _token("member"))

    assert response.status_code == 403


@pytest.mark.parametrize("site", REFUSE_BEFORE_ANY_WORK, ids=REFUSE_BEFORE_ANY_WORK)
async def test_admin_with_node_up_passes(node: _Node, site: str) -> None:
    assert (await _post(_app(SITES[site]), _token("admin"))).status_code == 200


@pytest.mark.parametrize("site", REFUSE_BEFORE_ANY_WORK, ids=REFUSE_BEFORE_ANY_WORK)
async def test_token_node_refuses_after_the_cached_sign_in_check_stays_a_refusal(node: _Node, site: str) -> None:
    """A refusal (Node's 401) is not "no answer": it stays the site's own 403, as at the shared seam."""
    app = _app(SITES[site])
    token = _token("admin")
    assert (await _post(app, token)).status_code == 200
    node.answer = lambda _r: httpx.Response(401, json={"error": "session ended"})

    assert (await _post(app, token)).status_code == 403


async def test_a_refused_token_may_not_change_an_agents_service_account(node: _Node) -> None:
    app = _app(_agent_binding)
    token = _token("admin")
    assert (await _post(app, token)).status_code == 200
    node.answer = lambda _r: httpx.Response(401, json={"error": "session ended"})

    response = await _post(app, token)

    assert (response.status_code, response.json()["detail"], response.headers.get("retry-after")) == (
        403, BINDING_REFUSED, None,
    )


async def test_mcp_create_for_a_member_asks_node_once_and_is_personal(node: _Node) -> None:
    from app.api.routes.mcp_servers import _check_user_is_admin

    node.answer = lambda _r: httpx.Response(200, json={"role": "member"})
    seen: list[bool] = []

    async def site(request: Request) -> None:
        seen.append(await _check_user_is_admin("u1", request, request.app.state.config_service))

    assert (await _post(_app(site), _token("member"))).status_code == 200
    assert seen == [False]
    assert node.calls == 2  # one session check, one role lookup


async def test_toolset_create_scope_asks_node_once_for_a_member(node: _Node, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.routes import toolset_resolvers, toolsets
    from app.api.routes.toolsets import _scope_for_new_instance

    # The fake Node answers the role lookup (``fetch_caller_role``) that this case's admin check makes; a build that
    # binds another admin check asks Node another way and tests that check beside its own code.
    monkeypatch.setattr(toolsets, "check_user_is_admin", toolset_resolvers.check_user_is_admin)
    node.answer = lambda _r: httpx.Response(200, json={"role": "member"})
    scopes: list[str] = []

    async def site(request: Request) -> None:
        scopes.append(await _scope_for_new_instance(None, {"user_id": "u1"}, request, request.app.state.config_service))

    assert (await _post(_app(site), _token("member"))).status_code == 200
    assert scopes == ["personal"]
    assert node.calls == 2  # one session check, one role lookup


# --- confirmed_role itself ---------------------------------------------------------------------------------------


def test_no_answer_is_the_sign_in_503() -> None:
    with pytest.raises(AuthRejected) as caught:
        confirmed_role(CallerRole(CallerRoleStatus.UNKNOWN))

    error = caught.value
    assert (error.status_code, error.detail, error.headers, error.reason) == (
        503, SIGN_IN_503, {"Retry-After": "5"}, "unconfirmed",
    )


@pytest.mark.parametrize(
    "caller",
    [CallerRole(CallerRoleStatus.VALID, "admin"), CallerRole(CallerRoleStatus.VALID), CallerRole(CallerRoleStatus.REJECTED)],
    ids=["admin", "member", "refused"],
)
def test_an_answer_is_returned_as_it_is(caller: CallerRole) -> None:
    assert confirmed_role(caller) is caller


def test_each_call_raises_its_own_exception() -> None:
    """An exception carries its request's traceback, so two requests must never share one."""
    errors = []
    for _ in range(2):
        with pytest.raises(AuthRejected) as caught:
            confirmed_role(CallerRole(CallerRoleStatus.UNKNOWN))
        errors.append(caught.value)

    assert errors[0] is not errors[1]
