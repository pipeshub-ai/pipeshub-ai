"""A tool that raises ``RunAborted`` ends the run: the model is not asked again."""

import pytest
from langchain_core.tools import StructuredTool

from app.agent_loop_lib.core.exceptions import RunAborted
from app.agent_loop_lib.core.messages import ToolCall
from app.agent_loop_lib.tools.base import Tool, ToolOutput
from app.agents.agent_loop.tool_adapter import PipesHubStructuredToolAdapter
from tests.unit.agent_loop_lib.agent.test_agent_step_outcomes import (
    _GOAL,
    _build,
    _NoteTool,
)
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport


class _AbortingTool(_NoteTool):
    async def execute(self, **_kwargs: object) -> ToolOutput:
        raise RunAborted("the settings can't be read")


def _aborting_structured_tool() -> Tool:
    async def note(text: str) -> str:
        raise RunAborted(text)

    structured = StructuredTool.from_function(coroutine=note, name="note", description="Takes a note")
    return PipesHubStructuredToolAdapter(structured, "test", "note")


@pytest.mark.parametrize("make_tool", [_AbortingTool, _aborting_structured_tool])
async def test_the_run_fails_and_the_model_is_not_asked_again(make_tool: type[Tool]) -> None:
    tool = make_tool()
    transport = ScriptedTransport().add_tool_call(ToolCall(id="1", name=tool.name, arguments={"text": "x"})).add_text("answered anyway")
    agent, _ = _build(transport, tool=tool)
    with pytest.raises(RunAborted):
        await agent.run(_GOAL)
