"""``app.edition.AGENTS_RUN_AS_THE_CALLER``: a build that sets it runs every agent, a service-account one too, as
the identified person asking. A build that leaves it off keeps a service-account agent's own identity
(``test_service_account_identity.py``)."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import app.api.routes.agent  # noqa: F401 - mounted before the fixture sets the switch, which its routes read at import
from app import edition
from app.harness.assembly.context import RunContext
from app.harness.assembly.tool_environment import _identity
from harness_core.driver import RunRefused
from tests.unit.harness.assembly.world import ORG, agent_doc, claim, pinned_spec

PERSON = {"_key": "key-alice", "userId": "user-alice", "orgId": ORG, "email": "alice@corp.example", "fullName": "Alice"}


@pytest.fixture(autouse=True)
def _as_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition, "AGENTS_RUN_AS_THE_CALLER", True)


def _graph() -> MagicMock:
    graph = MagicMock()
    graph.get_user_by_user_id = AsyncMock(return_value=dict(PERSON))
    graph.get_document = AsyncMock(return_value=dict(PERSON))
    graph.check_agent_permission = AsyncMock(return_value=None)
    return graph


async def test_a_service_identity_starts_no_run() -> None:
    run = RunContext.from_claim(claim(pinned_spec(tool_ids=[]))).model_copy(update={"via": "service"})
    graph = _graph()
    with pytest.raises(RunRefused) as refused:
        await _identity(run, agent_doc(isServiceAccount=True), graph, logging.getLogger("t"))
    assert refused.value.error_type == "unidentified_caller"
    graph.get_user_by_user_id.assert_not_awaited()


async def test_a_service_account_agent_runs_as_the_person_asking() -> None:
    run = RunContext.from_claim(claim(pinned_spec(tool_ids=[])))
    graph = _graph()
    info, service_account = await _identity(run, agent_doc(isServiceAccount=True), graph, logging.getLogger("t"))
    assert service_account is False
    assert info["userId"] == run.actor_id
    graph.check_agent_permission.assert_not_awaited()  # the org's agent: the run-definition route checked its org


def test_a_service_account_agent_on_the_chat_stream_acts_as_the_caller() -> None:
    """The legacy loop's chat stream (the harness off, or admission's legacy route) reads the switch as the harness does."""
    from app.api.routes.agent import _runs_on_service_identity
    assert _runs_on_service_identity({"isServiceAccount": True}) is False
    assert _runs_on_service_identity({"isServiceAccount": False}) is False


def test_without_the_switch_a_service_account_agent_keeps_its_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.routes.agent import _runs_on_service_identity
    monkeypatch.setattr(edition, "AGENTS_RUN_AS_THE_CALLER", False)
    assert _runs_on_service_identity({"isServiceAccount": True}) is True


def test_with_the_switch_set_the_run_routes_refuse_the_slack_service_token() -> None:
    """The run definition and the legacy chat stream read the switch when they are mounted, so they are checked in a
    process of their own."""
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    script = textwrap.dedent("""
        import asyncio
        from types import SimpleNamespace
        from app import edition
        edition.AGENTS_RUN_AS_THE_CALLER = True
        from fastapi import HTTPException
        from app.api.middlewares.auth import AUTH_POLICY_ATTR
        from app.api.routes.agent import router
        user = {"orgId": "org-1", "userId": "5f0c0ffee0ddba11ab5e0001", "token_type": "scoped",
                "scopes": ["conversation:create"], "isServiceAccount": True}
        async def check(route):
            for dependency in route.dependant.dependencies:
                if getattr(dependency.call, AUTH_POLICY_ATTR, None) is not None:
                    await dependency.call(SimpleNamespace(state=SimpleNamespace(user=user)))
        for path in ("/{agent_id}/run-definition", "/{agent_id}/chat/stream"):
            [route] = [r for r in router.routes if getattr(r, "path", "") == path]
            try:
                asyncio.run(check(route))
            except HTTPException as exc:
                print(path, "status", exc.status_code)
            else:
                print(path, "admitted")
    """)
    root = Path(__file__).resolve().parents[4]
    done = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=300,
                          env={**__import__("os").environ, "PYTHONPATH": str(root)}, check=False)
    assert done.stdout.strip().splitlines()[-2:] == ["/{agent_id}/run-definition status 403", "/{agent_id}/chat/stream status 403"], \
        done.stderr[-2000:]


async def _chat_stream(agent_org: str) -> bool:
    """The legacy loop's chat stream for a service-account agent whose creator is in ``agent_org``: whether the loop ran
    (a refusal raises)."""
    import json
    from contextlib import ExitStack

    from app.api.routes.agent import chat_stream
    from tests.support.bound_org import bind_test_org

    ran: list[bool] = []

    async def _loop(*_args: object, **_kwargs: object):  # noqa: ANN202
        ran.append(True)
        return
        yield  # pragma: no cover - marks this an async generator

    graph = AsyncMock()
    graph.get_agent = AsyncMock(return_value={
        "_key": "agent-1", "name": "agent", "knowledge": [], "toolsets": [], "models": [],
        "createdBy": "creator-key", "isServiceAccount": True,
    })
    graph.get_document = AsyncMock(return_value={"_key": "creator-key", "orgId": agent_org, "userId": "creator"})
    graph.check_agent_permission = AsyncMock(return_value=None)
    services = {"graph_provider": graph, "retrieval_service": MagicMock(), "reranker_service": MagicMock(),
                "config_service": AsyncMock(), "logger": logging.getLogger("as-the-caller")}
    request = MagicMock()
    request.body = AsyncMock(return_value=json.dumps({"query": "q"}).encode())
    request.headers = {}
    route_patches = [
        ("get_services", {"new_callable": AsyncMock, "return_value": services}),
        ("_get_user_context", {"return_value": {"userId": "user-alice", "orgId": ORG}}),
        ("_get_user_document", {"new_callable": AsyncMock, "return_value": dict(PERSON)}),
        ("_get_org_info", {"new_callable": AsyncMock, "return_value": {"orgId": ORG, "accountType": "enterprise"}}),
        ("get_llm_for_chat", {"new_callable": AsyncMock, "return_value": (MagicMock(), {}, {})}),
        ("load_entity_vector_store", {"new_callable": AsyncMock, "return_value": None}),
        ("resolve_web_search", {"new_callable": AsyncMock, "return_value": None}),
        ("run_agent_loop_stream", {"new": _loop}),
    ]
    with ExitStack() as stack:
        for _ in bind_test_org(ORG):
            for target, kwargs in route_patches:
                stack.enter_context(patch(f"app.api.routes.agent.{target}", **kwargs))
            for target in ("app.services.featureflag.platform_settings.is_actions_enabled",
                           "app.services.featureflag.platform_settings.is_user_context_enabled",
                           "app.agents.mcp.service.is_mcp_enabled"):
                stack.enter_context(patch(target, new_callable=AsyncMock, return_value=False))
            response = await chat_stream(request, "agent-1")
            [chunk async for chunk in response.body_iterator]
    return bool(ran)


@pytest.mark.parametrize("as_the_caller", [False, True])
async def test_the_chat_stream_refuses_a_service_account_agent_of_another_org(monkeypatch: pytest.MonkeyPatch,
                                                                              as_the_caller: bool) -> None:
    monkeypatch.setattr(edition, "AGENTS_RUN_AS_THE_CALLER", as_the_caller)
    with pytest.raises(HTTPException) as refused:
        await _chat_stream("org-2")
    assert refused.value.status_code == 404


async def test_with_the_switch_the_chat_stream_runs_an_org_service_account_agent_as_the_caller() -> None:
    assert await _chat_stream(ORG) is True
