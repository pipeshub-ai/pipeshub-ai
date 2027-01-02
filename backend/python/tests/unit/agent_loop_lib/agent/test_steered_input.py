"""A question sent while a run goes on is read before the next model call, and the run goes on.

Drives a real `Agent` with a scripted model; the tool plays the user pressing send while it runs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.agent_loop_lib.core.messages import ToolCall, UserMessage
from app.agents.agent_loop.cancellation.registry import RunOwner
from app.agents.agent_loop.steering import SteeredInput, SteerRegistry
from tests.unit.agent_loop_lib.agent.test_agent_step_outcomes import (
    _GOAL,
    _build,
    _NoteTool,
)
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

if TYPE_CHECKING:
    from app.agent_loop_lib.tools.base import ToolOutput

_OWNER = RunOwner(user_id="u1", org_id="o1", conversation_id="c1")


class _SendingTool(_NoteTool):
    """A tool whose run takes long enough for the user to send a question."""

    def __init__(self, registry: SteerRegistry, *, text: str = "also check 2025") -> None:
        super().__init__()
        self._registry = registry
        self._text = text

    async def execute(self, **kwargs: object) -> ToolOutput:
        self._registry.steer("run", _OWNER, SteeredInput(id="m1", text=self._text))
        return await super().execute(**kwargs)


def _user_texts(messages: list) -> list[str]:
    return [str(m.content) for m in messages if isinstance(m, UserMessage)]


async def test_the_question_is_in_the_next_model_call_and_the_run_finishes_normally() -> None:
    registry = SteerRegistry()
    inbox = registry.register("run", _OWNER)
    transport = ScriptedTransport().add_tool_call(
        ToolCall(id="n1", name="note", arguments={"text": "a"}),
    ).add_text("done")
    agent, _ = _build(transport, tool=_SendingTool(registry), steer_inbox=inbox)

    result = await agent.run(_GOAL)

    assert result.success is True
    assert len(transport.calls) == 2
    assert "also check 2025" not in " ".join(_user_texts(transport.calls[0]["messages"]))
    last = _user_texts(transport.calls[1]["messages"])[-1]
    assert "also check 2025" in last
    assert "still finish their earlier request" in last
    assert inbox.read_ids == ["m1"]


async def test_a_question_that_arrives_with_the_last_answer_is_left_unread_for_the_client_to_resend() -> None:
    registry = SteerRegistry()
    inbox = registry.register("run", _OWNER)
    transport = ScriptedTransport().add_text("done")
    agent, _ = _build(transport, steer_inbox=inbox)
    registry.steer("run", _OWNER, SteeredInput(id="m1", text="too late"))

    result = await agent.run(_GOAL)

    assert result.success is True
    assert len(transport.calls) == 1
    assert inbox.read_ids == []


async def test_a_run_with_no_inbox_is_as_it_was() -> None:
    transport = ScriptedTransport().add_tool_call(
        ToolCall(id="n1", name="note", arguments={"text": "a"}),
    ).add_text("done")
    agent, _ = _build(transport)

    result = await agent.run(_GOAL)

    assert result.success is True
    assert len(transport.calls) == 2
