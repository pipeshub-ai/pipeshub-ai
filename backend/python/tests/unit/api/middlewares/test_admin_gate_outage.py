"""An admin check Node cannot answer is the sign-in 503, not "you are not an administrator".

The edition's ``check_user_is_admin`` asks Node for the caller's live role on every call (no cache). The sign-in
check before it may be answered from the 30 s session cache, so a Node blip in that window reaches the admin
check alone. ``CallerRole.is_admin`` reads Node's UNKNOWN as False, so the seam itself must turn "no answer" into
the sign-in 503 (``reason=unconfirmed``, ``Retry-After: 5``) that the auth middleware gives when Node cannot answer.
"""

from __future__ import annotations

import time
from contextlib import ExitStack
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
from fastapi import Depends, FastAPI

from app import edition_config  # must load before the route modules
from app.api.middlewares import auth as auth_module
from app.api.middlewares.admin_gate import require_admin_caller
from app.api.middlewares.auth import AuthRejected, authMiddleware, unconfirmed_caller
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

JWT_SECRET = "session-secret-for-admin-gate-tests-0123"
SCOPED_SECRET = "scoped-secret-for-admin-gate-tests-0123"
NODE = "http://node.admin-gate.test"
SIGN_IN_503 = "We couldn't confirm your sign-in just now. Please try again in a few seconds."
NOT_ADMIN = "Only administrators can do this."
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _token(role: str) -> str:
    now = int(time.time())
    claims = {"iat": now, "exp": now + 600, "sst": now * 1000, "userId": "u1", "orgId": "o1", "role": role}
    return jwt.encode(claims, JWT_SECRET, "HS256")


class _Config:
    """Answers every key with one document (the secrets the auth check reads and the Node endpoint); no session ended."""

    async def get_config(self, key: str, **kwargs: object) -> object:
        if key == auth_module.REPLAY_STATE_KEY:
            return {"state": "done", "at": 1, "instance": "node-1"}  # Node's records are complete: its answers may be reused
        if key.startswith(auth_module.SESSION_ENDED_PREFIX):
            return None
        return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET, "nodejs": {"endpoint": NODE}}


class _Node:
    """Node's GET /api/v1/users/me/role, switchable between an answer and an outage."""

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


def _app() -> FastAPI:
    app = FastAPI()
    config = _Config()
    app.container = SimpleNamespace(logger=lambda: MagicMock(), config_service=lambda: config)  # type: ignore[attr-defined]

    @app.post("/admin-only", dependencies=[Depends(authMiddleware), Depends(require_admin_caller)])
    async def admin_only() -> dict[str, bool]:
        return {"ok": True}

    return app


async def _post(token: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=_app())
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://python.test") as client:
        return await client.post("/admin-only", headers={"Authorization": f"Bearer {token}"})


def _connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("node is down", request=request)


# ---------------------------------------------------------------------------
# HTTP level: real authMiddleware, real admin gate, real fetch_caller_role; Node faked at the transport
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "outage",
    [
        _connect_error,
        lambda _r: httpx.Response(503, json={"error": "down"}),
        lambda _r: httpx.Response(429, json={"error": "slow down"}),
        lambda _r: httpx.Response(200, content=b"<html>proxy</html>"),
    ],
    ids=["connect_error", "node_503", "node_429", "non_json_200"],
)
async def test_admin_whose_role_node_cannot_confirm_gets_the_sign_in_503(node: _Node, outage) -> None:
    token = _token("admin")
    assert (await _post(token)).status_code == 200  # warms the 30 s session cache
    node.answer = outage

    response = await _post(token)

    assert node.calls == 3  # session check once (cached), admin check twice: the blip reaches the gate only
    assert (response.status_code, response.json()["detail"], response.headers.get("retry-after")) == (
        503, SIGN_IN_503, "5",
    )


async def test_member_is_still_refused_403(node: _Node) -> None:
    node.answer = lambda _r: httpx.Response(200, json={"role": "member"})

    response = await _post(_token("member"))

    assert (response.status_code, response.json()["detail"]) == (403, NOT_ADMIN)


async def test_admin_with_node_up_passes(node: _Node) -> None:
    assert (await _post(_token("admin"))).status_code == 200


async def test_token_node_refuses_after_the_cached_sign_in_check_is_not_a_503(node: _Node) -> None:
    """REJECTED (Node's 401) stays a refusal: only "no answer" becomes the 503."""
    token = _token("admin")
    assert (await _post(token)).status_code == 200
    node.answer = lambda _r: httpx.Response(401, json={"error": "session ended"})

    response = await _post(token)

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Unit level: the edition seam every admin check goes through (gate, toolsets, skills candidates)
# ---------------------------------------------------------------------------


def _role(status: CallerRoleStatus, role: str = "admin") -> AsyncMock:
    return AsyncMock(return_value=CallerRole(status, role))  # type: ignore[arg-type]


async def test_seam_answers_unknown_with_the_sign_in_503() -> None:
    from app.api.routes.toolset_resolvers import check_user_is_admin

    with patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(CallerRoleStatus.UNKNOWN)):
        with pytest.raises(AuthRejected) as caught:
            await check_user_is_admin("u1", "o1", MagicMock(), AsyncMock())

    exc = caught.value
    assert (exc.status_code, exc.detail, exc.headers, exc.reason) == (503, SIGN_IN_503, {"Retry-After": "5"}, "unconfirmed")


@pytest.mark.parametrize(
    ("status", "role", "expected"),
    [(CallerRoleStatus.VALID, "admin", True), (CallerRoleStatus.VALID, "member", False),
     (CallerRoleStatus.REJECTED, "member", False)],
)
async def test_seam_answers_known_roles_as_before(status, role, expected) -> None:
    from app.api.routes.toolset_resolvers import check_user_is_admin

    with patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(status, role)):
        assert await check_user_is_admin("u1", "o1", MagicMock(), AsyncMock()) is expected


async def test_seam_without_a_request_is_not_admin_and_asks_nobody() -> None:
    from app.api.routes.toolset_resolvers import check_user_is_admin

    with patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(CallerRoleStatus.UNKNOWN)) as ask:
        assert await check_user_is_admin("u1", "o1", None, AsyncMock()) is False
    ask.assert_not_awaited()


async def test_toolset_admin_write_is_a_503_not_a_403_when_the_role_is_unknown() -> None:
    """The toolsets wrapper (10 call lines) goes through the seam, e.g. 'Only administrators can update OAuth ...'."""
    from app.api.routes import toolsets

    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    with patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(CallerRoleStatus.UNKNOWN)):
        with pytest.raises(AuthRejected) as caught:
            await toolsets._check_user_is_admin("u1", request, AsyncMock())

    assert caught.value.status_code == 503


async def test_skills_candidate_decision_is_a_503_when_the_role_is_unknown() -> None:
    from app.api.routes import skills

    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    with patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(CallerRoleStatus.UNKNOWN)):
        with pytest.raises(AuthRejected) as caught:
            await skills._decides_any_candidate(request)

    assert caught.value.status_code == 503


def test_edition_config_binds_the_oss_seam() -> None:
    from app.api.routes import toolset_resolvers

    assert edition_config.check_user_is_admin is toolset_resolvers.check_user_is_admin


def test_each_unconfirmed_answer_is_a_new_exception() -> None:
    """An exception carries its request's traceback: one shared instance would leak it into the next request."""
    first, second = unconfirmed_caller(), unconfirmed_caller()

    assert first is not second
    assert first.headers is not second.headers


async def test_the_seam_raises_a_new_exception_on_each_call() -> None:
    from app.api.routes.toolset_resolvers import check_user_is_admin

    raised = []
    with patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(CallerRoleStatus.UNKNOWN)):
        for _ in range(2):
            with pytest.raises(AuthRejected) as caught:
                await check_user_is_admin("u1", "o1", MagicMock(), AsyncMock())
            raised.append(caught.value)

    assert raised[0] is not raised[1]


def _member_request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    return request


async def _list_instances(stack: ExitStack) -> object:
    from app.api.routes import toolsets

    with_inline_auth = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "auth": {}}]
    stack.enter_context(patch.object(toolsets, "_load_toolset_instances", new=AsyncMock(return_value=with_inline_auth)))
    return await toolsets.get_toolset_instances(_member_request(), page=1, limit=50, search=None, config_service=AsyncMock())


async def _get_org_instance(stack: ExitStack) -> object:
    from app.api.routes import toolsets

    org_instance = {"_id": "i1", "orgId": "o1", "toolsetType": "jira"}
    stack.enter_context(patch.object(toolsets, "_find_instance", new=AsyncMock(return_value=org_instance)))
    return await toolsets.get_toolset_instance("i1", _member_request(), config_service=AsyncMock())


async def _list_oauth_configs(stack: ExitStack) -> object:
    from app.api.routes import toolsets

    return await toolsets.list_toolset_oauth_configs("jira", _member_request(), config_service=AsyncMock())


async def _pending_skill_candidates(stack: ExitStack) -> object:
    from app.api.routes import skills

    manager = MagicMock(get_pending_candidates=AsyncMock(return_value=[MagicMock()]))
    stack.enter_context(patch.object(skills, "_build_manager", new=AsyncMock(return_value=(manager, {}))))
    stack.enter_context(patch.object(skills, "_proposes_to", return_value=False))  # someone else's proposal
    return await skills.get_pending_candidates(_member_request())


@pytest.mark.parametrize(
    "read",
    [_list_instances, _get_org_instance, _list_oauth_configs, _pending_skill_candidates],
    ids=["toolset_instances", "org_toolset_instance", "toolset_oauth_configs", "pending_skill_candidates"],
)
async def test_reads_through_the_seam_are_a_503_not_a_narrowed_view_when_the_role_is_unknown(read) -> None:
    """Any caller, member or admin: without Node's answer the route cannot say which view is theirs."""
    with ExitStack() as stack:
        stack.enter_context(patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(CallerRoleStatus.UNKNOWN)))
        with pytest.raises(AuthRejected) as caught:
            await read(stack)

    assert caught.value.status_code == 503


async def test_toolset_tool_rules_read_is_a_503_not_a_narrowed_view_when_the_role_is_unknown() -> None:
    """A read through the seam answers the 503 for every caller, not ``canEdit: false`` (an admin shown as a member)."""
    from app.api.routes import toolsets

    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    org_instance = {"_id": "i1", "orgId": "o1", "toolsetType": "jira"}
    with patch.object(toolsets, "_find_instance", new=AsyncMock(return_value=org_instance)), \
         patch.object(toolsets, "_require_tool_rules"), \
         patch.object(toolsets.tool_approvals, "load_instance_rules", new=AsyncMock(return_value=SimpleNamespace(tools={}))), \
         patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(CallerRoleStatus.UNKNOWN)):
        with pytest.raises(AuthRejected) as caught:
            await toolsets.get_toolset_tool_rules("i1", request, config_service=AsyncMock())

    assert caught.value.status_code == 503


async def test_agent_oauth_callback_says_access_could_not_be_checked_when_the_role_is_unknown() -> None:
    """The one caller that catches the seam's raise: an agent's OAuth callback answers JSON, not "no permission"."""
    from app.api.routes import toolsets

    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    state = toolsets._encode_state_with_instance("orig-state", "i1", "agent-1", is_agent=True)
    agent = {"can_edit": True, "isServiceAccount": True}
    with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=agent)), \
         patch.object(toolsets, "agent_credentials_admin_only", return_value=True), \
         patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=_role(CallerRoleStatus.UNKNOWN)):
        result = await toolsets.handle_toolset_oauth_callback(
            request, code="code", state=state, error=None, base_url="http://app.test", config_service=AsyncMock(),
        )

    assert (result["success"], result["error"], result["error_message"]) == (
        False, "agent_auth_error", "We couldn't check your access to this agent. Please try again.",
    )
