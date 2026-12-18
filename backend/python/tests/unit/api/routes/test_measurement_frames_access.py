"""``includeRetrievalContext`` turns on the run's measurement frames, which carry per-call cache reads and writes: they
tell when the same prompt was sent before. Only an org admin or a service account (evaluation clients run as one) gets
them; a member's flag is dropped, whatever the request body says. The role is the stored one, asked of Node, never the
token's claim."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import status

from app.api.middlewares import auth
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.routes import chatbot
from tests.support.agent_routes import USERS, InMemoryGraph, as_user, make_client
from tests.unit.api.routes.test_agent_chat_route import FakeLoop

_ADMIN = {**USERS["bob"], "role": "admin"}
_MEMBER = {**USERS["bob"], "role": "member"}


def _stored(monkeypatch: pytest.MonkeyPatch, role: str | None) -> AsyncMock:
    """What Node answers for the caller's stored role (None: Node could not answer)."""
    answer = CallerRole(CallerRoleStatus.UNKNOWN) if role is None else CallerRole(CallerRoleStatus.VALID, role=role)
    lookup = AsyncMock(return_value=answer)
    monkeypatch.setattr(auth, "fetch_caller_role", lookup)
    return lookup


def _request(user: dict[str, Any] | None) -> Any:  # noqa: ANN401
    return SimpleNamespace(state=SimpleNamespace(user=user), app=SimpleNamespace(container=MagicMock()))


@pytest.mark.parametrize(("user", "stored", "allowed"), [
    (_MEMBER, "member", False),
    ({**USERS["bob"]}, "member", False),
    (_ADMIN, "admin", True),
    (_ADMIN, "member", False),  # a demoted admin's unexpired token: the stored role wins
    (_MEMBER, "admin", True),
    ({**_MEMBER, "isServiceAccount": True}, "member", True),
    ({**_MEMBER, "actsAsServiceAccount": True}, "member", True),
    ({**_MEMBER, "isServiceAccount": "true"}, "member", False),  # only the verified claim's boolean
])
async def test_only_admins_and_service_accounts_receive_the_frames(
    monkeypatch: pytest.MonkeyPatch, user: dict[str, Any], stored: str, allowed: bool,
) -> None:
    _stored(monkeypatch, stored)
    assert await auth.may_receive_measurement_frames(_request(user)) is allowed


async def test_a_stored_role_that_cannot_be_read_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """An outage is not an absence: no answer from Node fails the request rather than read as a member."""
    _stored(monkeypatch, None)
    with pytest.raises(auth.AuthRejected) as refused:
        await auth.may_receive_measurement_frames(_request(_MEMBER))
    assert refused.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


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


async def _chat_route_flag(monkeypatch: pytest.MonkeyPatch, user: dict[str, Any], stored: str) -> bool:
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
