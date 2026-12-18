"""``includeRetrievalContext`` turns on the run's measurement frames, which carry per-call cache reads and writes: they
tell when the same prompt was sent before. Only an org admin or a service account (evaluation clients run as one) gets
them; a member's flag is dropped, whatever the request body says. The role and the kind of account are the stored ones,
asked of Node, never a claim on the token. The frames are extra: a role Node does not answer in time drops them, and the
turn is still answered."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import status

from app.api.middlewares import auth
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.routes import chatbot
from tests.support.agent_routes import USERS, InMemoryGraph, as_user, make_client
from tests.unit.api.routes.test_agent_chat_route import FakeLoop

_ADMIN = {**USERS["bob"], "role": "admin"}
_MEMBER = {**USERS["bob"], "role": "member"}
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _stored(
    monkeypatch: pytest.MonkeyPatch, role: str | None, kind: str = "person",
    state: CallerRoleStatus = CallerRoleStatus.VALID,
) -> AsyncMock:
    """What Node answers for the caller's stored role and kind (None: Node could not answer)."""
    answer = CallerRole(CallerRoleStatus.UNKNOWN) if role is None else CallerRole(state, role=role, kind=kind)
    lookup = AsyncMock(return_value=answer)
    monkeypatch.setattr(auth, "fetch_caller_role", lookup)
    return lookup


def _request(user: dict[str, Any] | None, headers: dict[str, str] | None = None) -> Any:  # noqa: ANN401
    return SimpleNamespace(
        state=SimpleNamespace(user=user), headers=headers or {}, app=SimpleNamespace(container=MagicMock()),
    )


@pytest.mark.parametrize(("user", "stored", "kind", "allowed"), [
    (_MEMBER, "member", "person", False),
    ({**USERS["bob"]}, "member", "person", False),
    (_ADMIN, "admin", "person", True),
    (_ADMIN, "member", "person", False),  # a demoted admin's unexpired token: the stored role wins
    (_MEMBER, "admin", "person", True),
    (_MEMBER, "member", "service", True),  # a service account, whatever its token claims
    ({**_MEMBER, "isServiceAccount": True}, "member", "person", False),  # a claim the store does not back
    ({**_MEMBER, "actsAsServiceAccount": True}, "member", "person", False),
])
async def test_only_admins_and_service_accounts_receive_the_frames(
    monkeypatch: pytest.MonkeyPatch, user: dict[str, Any], stored: str, kind: str, allowed: bool,
) -> None:
    _stored(monkeypatch, stored, kind)
    assert await auth.may_receive_measurement_frames(_request(user)) is allowed


async def test_an_unread_role_serves_the_turn_without_the_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    """The frames are extra: no answer from Node drops them, and the turn goes on (the call does not raise)."""
    _stored(monkeypatch, None)
    assert await auth.may_receive_measurement_frames(_request(_ADMIN)) is False


async def test_a_lookup_that_raises_drops_the_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "fetch_caller_role", AsyncMock(side_effect=RuntimeError("config store down")))
    assert await auth.may_receive_measurement_frames(_request(_ADMIN)) is False


async def test_a_slow_lookup_is_cut_short_and_drops_the_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bounded well under the lookup's own 5 s: the turn waits for the role no longer than that."""
    assert auth.MEASUREMENT_ROLE_TIMEOUT_S <= 0.3
    never = asyncio.Event()

    async def hangs(*_args: object) -> CallerRole:
        await never.wait()
        return CallerRole(CallerRoleStatus.VALID, role="admin")

    monkeypatch.setattr(auth, "fetch_caller_role", hangs)
    monkeypatch.setattr(auth, "MEASUREMENT_ROLE_TIMEOUT_S", 0.01)
    assert await auth.may_receive_measurement_frames(_request(_ADMIN)) is False


async def test_a_revoked_token_is_refused_401(monkeypatch: pytest.MonkeyPatch) -> None:
    """Node refused the token: that is the 401 it is everywhere, not a member."""
    _stored(monkeypatch, "member", state=CallerRoleStatus.REJECTED)
    with pytest.raises(auth.AuthRejected) as refused:
        await auth.may_receive_measurement_frames(_request(_ADMIN))
    assert refused.value.status_code == status.HTTP_401_UNAUTHORIZED


async def test_a_service_accounts_own_service_token_keeps_the_frames() -> None:
    """A token minted for a service account (``svc-system:`` client): the request carries no service-account claim,
    and Node's ``/users/me/role`` answers its stored kind."""
    user = {**USERS["bob"], "principalKind": "service_account", "role": "member"}
    seen: list[httpx.Request] = []

    def node(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"role": "member", "kind": "service"})

    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"nodejs": {"endpoint": "http://nodejs:3000"}})
    client = patch(
        "app.api.middlewares.caller_role.httpx.AsyncClient",
        side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(node), **kw),
    )
    with client, patch.object(auth, "get_config_service", AsyncMock(return_value=config)):
        allowed = await auth.may_receive_measurement_frames(
            _request(user, {"authorization": "Bearer svc-account-token"}),
        )
    assert allowed is True
    assert len(seen) == 1


@pytest.fixture
def loop(monkeypatch: pytest.MonkeyPatch) -> FakeLoop:
    fake = FakeLoop()
    monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", fake)

    async def llm(*_a: object, **_k: object) -> tuple[object, dict, dict]:
        return object(), {"isMultimodal": False, "provider": "openai"}, {}
    monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", llm)
    return fake


def _agent_route_flag(loop: FakeLoop, monkeypatch: pytest.MonkeyPatch, caller: str, stored: str) -> object:
    _stored(monkeypatch, stored)
    graph = InMemoryGraph()
    graph.add_agent("shared", "alice", share_with_org=True)
    client, _ = make_client(graph, extra_users={"member": _MEMBER, "admin": _ADMIN})
    response = client.post(
        "/api/v1/agent/shared/chat/stream", headers=as_user(caller),
        json={"query": "hi", "includeRetrievalContext": True},
    )
    assert response.status_code == 200, response.text
    return loop.calls[-1]["query_info"]["includeRetrievalContext"]


def check_agent_route(loop: FakeLoop, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _agent_route_flag(loop, monkeypatch, "member", "member") is False, "a member's flag must not reach the agent loop"
    assert _agent_route_flag(loop, monkeypatch, "admin", "admin") is True


def test_the_agent_route_drops_a_members_flag_and_keeps_an_admins(
    loop: FakeLoop, monkeypatch: pytest.MonkeyPatch,
) -> None:
    check_agent_route(loop, monkeypatch)


def test_mutant_route_without_the_check_is_caught(loop: FakeLoop, monkeypatch: pytest.MonkeyPatch) -> None:
    async def always(_request: object) -> bool:
        return True

    monkeypatch.setattr("app.api.routes.agent.may_receive_measurement_frames", always)
    with pytest.raises(AssertionError, match="must not reach"):
        check_agent_route(loop, monkeypatch)


async def _chat_route_flag(monkeypatch: pytest.MonkeyPatch, user: dict[str, Any], stored: str | None) -> bool:
    """The chat route's flag as its first step (the chat extension's preflight) receives it; the turn stops there."""
    _stored(monkeypatch, stored)
    seen: list[bool] = []

    async def nothing() -> Any:  # noqa: ANN401
        return
        yield

    async def preflight(query_info: Any, **_kwargs: object) -> Any:  # noqa: ANN401
        seen.append(query_info.includeRetrievalContext)
        return nothing()

    monkeypatch.setattr(chatbot, "get_chat_extension", lambda: SimpleNamespace(preflight=preflight))
    request = MagicMock()
    request.state.user = user
    stream = chatbot._stream_chat_via_agent_loop(
        request, chatbot.ChatQuery(query="q", includeRetrievalContext=True), MagicMock(), MagicMock(), MagicMock(),
    )
    _ = [chunk async for chunk in stream]
    (flag,) = seen
    return flag


async def test_the_chat_route_drops_a_members_flag_and_keeps_an_admins(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _chat_route_flag(monkeypatch, _MEMBER, "member") is False
    assert await _chat_route_flag(monkeypatch, _ADMIN, "admin") is True
    assert await _chat_route_flag(monkeypatch, _ADMIN, "member") is False  # the token says admin, the store does not


async def test_the_chat_route_answers_without_the_frames_when_the_role_is_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _chat_route_flag(monkeypatch, _ADMIN, None) is False


async def test_no_lookup_without_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = _stored(monkeypatch, "admin")
    request = MagicMock()
    request.state.user = _ADMIN
    seen: list[bool] = []

    async def nothing() -> Any:  # noqa: ANN401
        return
        yield

    async def preflight(query_info: Any, **_kwargs: object) -> Any:  # noqa: ANN401
        seen.append(query_info.includeRetrievalContext)
        return nothing()

    monkeypatch.setattr(chatbot, "get_chat_extension", lambda: SimpleNamespace(preflight=preflight))
    stream = chatbot._stream_chat_via_agent_loop(
        request, chatbot.ChatQuery(query="q"), MagicMock(), MagicMock(), MagicMock(),
    )
    _ = [chunk async for chunk in stream]
    assert seen == [False]
    assert lookup.await_count == 0
