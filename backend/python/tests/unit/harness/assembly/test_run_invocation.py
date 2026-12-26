"""Who drives a harness run (``AgentContext.invocation``), set as the classic chat path sets it.

The classic path's ``/chat/stream`` turn is the built-in assistant's, and its agent route is the assistant's when it
runs as the placeholder agent, else the saved agent's (``stream_bridge``). A harness run is built from its pin
instead, so it decides the same from what it pinned: a chat grant or the system assistant definition is the
assistant, any other agent is the saved agent, and a run another run started is a sub-agent. Tools that read
``tool_state["invocation"]`` act on it, so a run built without it reads as the most restricted value.

Its toolsets load without what the chat extension skips for the run, as the classic factory's do.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.run_definition import ASSISTANT_AGENT_KEY
from app.harness.assembly.context import RunContext
from app.harness.assembly.tool_environment import build_tool_environment
from app.modules.agents.chat_extension import get_chat_extension
from harness_core.contracts import dump_contract, validate_contract
from harness_core.contracts.generated.run_spec import RunSpec
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w
from .test_parity import _durable_turn_one

if TYPE_CHECKING:
    from collections.abc import Iterator

ASSISTANT: dict[str, Any] = {
    "systemPrompt": "You are a helpful AI assistant with access to various tools and knowledge sources.",
    "models": [],
    "toolsets": copy.deepcopy(w.agent_doc()["toolsets"]),
    "mcpServers": [],
    "knowledge": [{"connectorId": "kb-1", "type": "KB"}],
}
GRANT = ["jira@inst-42/search_issues"]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    with w.deployment():
        yield


def _with(spec: RunSpec, *, agent: dict[str, Any] | None = None, run_kind: str | None = None,
          sub_agent: dict[str, Any] | None = None) -> RunSpec:
    raw = dump_contract(spec)
    if agent is not None:
        raw["extensions"]["x.pipeshub"]["agent"] = agent
    if run_kind is not None:
        raw["runKind"] = run_kind
    if sub_agent is not None:
        raw["extensions"]["x.pipeshub"]["subAgent"] = sub_agent
    return validate_contract(RunSpec, raw)


def _assistant_spec(**kwargs: Any) -> RunSpec:  # noqa: ANN401
    agent = {"agentKey": ASSISTANT_AGENT_KEY, "definitionVersion": 1, "mode": "quick"}
    return _with(w.pinned_spec(tool_ids=GRANT), agent=agent, **kwargs)


def _chat_spec() -> RunSpec:
    return w.pinned_spec(
        tool_ids=[], kb=[], agent=False, chat={"mode": "internal_search", "internalSearch": True}, strict_scope=False
    )


async def _environment(spec: RunSpec, services: w.Services, *, chat_mode: str = "agent") -> Any:  # noqa: ANN401
    run = RunContext.from_claim(w.claim(spec, chat_mode=chat_mode))
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    with patch("app.api.routes.agent.get_assistant_agent", AsyncMock(return_value=(copy.deepcopy(ASSISTANT), {}))), \
         patch("app.api.routes.chatbot.load_system_prompts", AsyncMock(return_value={})):
        return await build_tool_environment(run, services, await w.model_factory(port)(run, services))


def _chat_services() -> w.Services:
    services = w.Services(agent={})
    services.retrieval.search_with_filters = AsyncMock(
        return_value={"status_code": 200, "searchResults": [], "virtual_to_record_map": {}}
    )
    return services


class TestInvocation:
    async def test_a_chat_turn_is_the_assistants(self) -> None:
        env = await _environment(_chat_spec(), _chat_services(), chat_mode="internal_search")
        assert env.chat is not None
        assert env.context.invocation == "assistant"
        assert env.context.tool_state["invocation"] == "assistant"

    async def test_the_assistants_agent_mode_is_the_assistants(self) -> None:
        env = await _environment(_assistant_spec(), w.Services())
        assert env.context.tool_state["is_placeholder_agent"] is True
        assert env.context.invocation == "assistant"
        assert env.context.tool_state["invocation"] == "assistant"

    async def test_a_saved_agent_run_is_the_saved_agents(self) -> None:
        env = await _environment(w.pinned_spec(tool_ids=GRANT), w.Services(agent=w.agent_doc()), chat_mode="quick")
        assert env.context.tool_state["is_placeholder_agent"] is False
        assert env.context.invocation == "saved_agent"
        assert env.context.tool_state["invocation"] == "saved_agent"

    async def test_a_child_of_the_assistants_run_is_a_sub_agent(self) -> None:
        env = await _environment(_assistant_spec(run_kind="child"), w.Services())
        assert env.context.invocation == "sub_agent"
        assert env.context.tool_state["invocation"] == "sub_agent"

    async def test_a_deep_sub_agent_is_a_sub_agent(self) -> None:
        sub_agent = {"role": "researcher", "toolNames": ["jira__search_issues"]}
        env = await _environment(_assistant_spec(run_kind="child", sub_agent=sub_agent), w.Services())
        assert env.context.invocation == "sub_agent"


class TestRunContext:
    def test_only_a_child_run_is_one(self) -> None:
        assert RunContext.from_claim(w.claim(_assistant_spec(run_kind="child"))).child is True
        assert RunContext.from_claim(w.claim(_assistant_spec())).child is False

    @pytest.mark.parametrize(
        ("run_kind", "assistant", "expected"),
        [(None, True, "assistant"), (None, False, "saved_agent"), ("child", True, "sub_agent"), ("child", False, "sub_agent")],
    )
    def test_invocation(self, run_kind: str | None, assistant: bool, expected: str) -> None:
        run = RunContext.from_claim(w.claim(_assistant_spec(run_kind=run_kind)))
        assert run.invocation(assistant=assistant) == expected


async def test_toolsets_load_without_what_the_chat_extension_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    """The classic factory leaves out the toolsets ``ChatExtension.skip_apps`` names for the run; so does the harness."""
    spec = w.pinned_spec(tool_ids=GRANT)
    _, _, shaped = await _durable_turn_one(w.Services(agent=w.agent_doc()), spec, "quick", "find the bug")
    loaded = {schema.name for schema in shaped.tools or []}
    assert any(name.startswith("artifacts__") for name in loaded)

    asked: list[Any] = []

    async def skip(context: Any) -> set[str]:  # noqa: ANN401
        asked.append(context)
        return {"artifacts"}

    monkeypatch.setattr(get_chat_extension(), "skip_apps", skip)
    _, _, shaped = await _durable_turn_one(w.Services(agent=w.agent_doc()), spec, "quick", "find the bug")
    loaded = {schema.name for schema in shaped.tools or []}
    assert asked and asked[0].harness_run
    assert not any(name.startswith("artifacts__") for name in loaded)
