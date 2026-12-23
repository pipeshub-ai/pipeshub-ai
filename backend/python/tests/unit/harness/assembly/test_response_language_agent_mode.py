"""The Labs answer language reaches Agent mode (the harness's native loop), as it reaches the classic chat route.

Labs' "Response language" is for the global assistant only: a saved Agent Builder agent keeps its own prompt. The
classic agent route sets ``response_language`` for the placeholder agent; the durable path builds its own query and
must set it too, or the loop falls back to the person's browser locale (English) whatever an admin chose.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agents.agent_loop.prompt_builder import PipesHubPromptBuilder
from app.agents.run_definition import ASSISTANT_AGENT_KEY
from app.harness.assembly.context import RunContext
from app.harness.assembly.tool_environment import build_tool_environment
from harness_core.contracts import dump_contract, validate_contract
from harness_core.contracts.generated.run_spec import RunSpec
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

_LABS = "app.services.featureflag.platform_settings.response_language"
_QUIET = {
    "_build_knowledge_context": MagicMock(return_value=""),
    "build_capability_summary": MagicMock(return_value=""),
    "_format_user_context": MagicMock(return_value=""),
}


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")
    with w.deployment():
        yield


def _assistant_run() -> RunContext:
    spec = dump_contract(w.pinned_spec(tool_ids=[], kb=[]))
    spec["extensions"]["x.pipeshub"]["agent"] = {"agentKey": ASSISTANT_AGENT_KEY, "definitionVersion": 1, "mode": "quick"}
    return RunContext.from_claim(w.claim(validate_contract(RunSpec, spec), chat_mode="agent", locale="en-US"))


async def _environment(run: RunContext, services: w.Services) -> Any:  # noqa: ANN401
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    assistant = AsyncMock(return_value=({"systemPrompt": "p", "models": [], "toolsets": [], "knowledge": []}, {}))
    with patch("app.api.routes.agent.get_assistant_agent", assistant), \
         patch("app.api.routes.chatbot.load_system_prompts", AsyncMock(return_value={})):
        return await build_tool_environment(run, services, await w.model_factory(port)(run, services))


async def _state(run: RunContext, services: w.Services) -> dict[str, Any]:
    return copy.copy((await _environment(run, services)).context.tool_state)


def _prompt(context: Any) -> str:  # noqa: ANN401
    builder = PipesHubPromptBuilder(context)
    spec = AgentSpec(
        name="pipeshub-agent", system_prompt=builder,
        model=ModelSpec(provider="lc", model="claude-opus-5-5"), loop=ReActLoop(), max_turns=4,
    )
    with patch.multiple("app.agents.agent_loop.prompt_builder", **_QUIET):
        stable, volatile = builder.build_blocks(
            spec, AgentRuntime(tool_registry=ToolRegistry()), Goal(description="q"), [], {},
        )
    return stable + volatile


async def test_agent_mode_of_the_global_assistant_gets_the_labs_language() -> None:
    with patch(_LABS, AsyncMock(return_value="German")):
        state = await _state(_assistant_run(), w.Services())
    assert state["response_language"] == "German"


async def test_the_agent_mode_prompt_says_the_labs_language_instead_of_the_browser_locale() -> None:
    with patch(_LABS, AsyncMock(return_value="German")):
        env = await _environment(_assistant_run(), w.Services())
    prompt = _prompt(env.context)
    assert "Write every answer to the user in German" in prompt
    assert "Write your answer in English" not in prompt


async def test_agent_mode_without_a_labs_language_has_none() -> None:
    with patch(_LABS, AsyncMock(return_value=None)):
        state = await _state(_assistant_run(), w.Services())
    assert state["response_language"] is None


async def test_a_saved_agent_keeps_its_own_prompt_whatever_labs_says() -> None:
    run = RunContext.from_claim(w.claim(w.pinned_spec(tool_ids=[], kb=[])))
    with patch(_LABS, AsyncMock(return_value="German")) as labs:
        state = await _state(run, w.Services(agent=w.agent_doc()))
    assert state["response_language"] is None
    labs.assert_not_awaited()
