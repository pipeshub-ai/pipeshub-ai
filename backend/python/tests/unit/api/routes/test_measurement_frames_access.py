"""``includeRetrievalContext`` turns on the run's measurement frames, which carry per-call cache reads and writes: they
tell when the same prompt was sent before. Only an org admin or a service account (evaluation clients run as one) gets
them; a member's flag is dropped, whatever the request body says."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.api.middlewares.auth import may_receive_measurement_frames
from tests.support.agent_routes import USERS, InMemoryGraph, as_user, make_client
from tests.unit.api.routes.test_agent_chat_route import FakeLoop

if TYPE_CHECKING:
    from collections.abc import Callable

_ADMIN = {**USERS["bob"], "role": "admin"}
_MEMBER = {**USERS["bob"], "role": "member"}


@pytest.mark.parametrize(("user", "allowed"), [
    (_MEMBER, False),
    ({**USERS["bob"]}, False),  # no role: a member
    (_ADMIN, True),
    ({**_MEMBER, "isServiceAccount": True}, True),
    ({**_MEMBER, "actsAsServiceAccount": True}, True),
    ({**_MEMBER, "isServiceAccount": "true"}, False),  # only the verified claim's boolean
    (None, False),
    ({}, False),
])
def test_only_admins_and_service_accounts_receive_the_frames(user: dict[str, Any] | None, allowed: bool) -> None:
    assert may_receive_measurement_frames(user) is allowed


@pytest.fixture
def loop(monkeypatch: pytest.MonkeyPatch) -> FakeLoop:
    fake = FakeLoop()
    monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", fake)

    async def llm(*_a: object, **_k: object) -> tuple[object, dict, dict]:
        return object(), {"isMultimodal": False, "provider": "openai"}, {}
    monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", llm)
    return fake


def _flag_reaching_the_loop(loop: FakeLoop, caller: str) -> object:
    graph = InMemoryGraph()
    graph.add_agent("shared", "alice", share_with_org=True)
    client, _ = make_client(graph, extra_users={"member": _MEMBER, "admin": _ADMIN})
    response = client.post(
        "/api/v1/agent/shared/chat/stream", headers=as_user(caller),
        json={"query": "hi", "includeRetrievalContext": True},
    )
    assert response.status_code == 200, response.text
    return loop.calls[-1]["query_info"]["includeRetrievalContext"]


def check_route(loop: FakeLoop) -> None:
    assert _flag_reaching_the_loop(loop, "member") is False, "a member's flag must not reach the agent loop"
    assert _flag_reaching_the_loop(loop, "admin") is True


def test_the_agent_route_drops_a_members_flag_and_keeps_an_admins(loop: FakeLoop) -> None:
    check_route(loop)


def test_mutant_route_without_the_check_is_caught(loop: FakeLoop, monkeypatch: pytest.MonkeyPatch) -> None:
    always: Callable[[object], bool] = lambda _user: True  # noqa: E731
    monkeypatch.setattr("app.api.routes.agent.may_receive_measurement_frames", always)
    with pytest.raises(AssertionError, match="must not reach"):
        check_route(loop)
