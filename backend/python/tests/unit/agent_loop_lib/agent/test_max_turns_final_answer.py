"""The answer-only turn after `max_turns` (`agent/loops.py::_finish_after_max_turns`,
`Agent.step(final_answer_only=True)`).

A run that hits the turn cap right after a tool turn has never shown the
model those tool results, and that turn's text is only the model's
narration before its calls. Returning that narration as "the answer" put a
sentence like "I'll join the member table to the ZIP codes and list the
names" on screen instead of the names. One extra turn without tool
execution lets the model answer from what it gathered.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.loops import LoopStrategy, ReActLoop, ReflexionLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.context import CancellationToken
from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.events.base import EventType
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.base import ParameterType, Tool, ToolOutput, ToolParameter
from app.agent_loop_lib.tools.builtin.planning.task_complete import TaskCompleteTool
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agent_loop_lib.transport.registry import TransportRegistry
from harness_core.models.output_bound import shortened
from tests.unit.agents.adapter.support.scripted_transport import (
    ScriptedStep,
    ScriptedTransport,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_NARRATION = "I'll join the member table to the ZIP codes and list the matching full names."
_ANSWER = "The members who grew up in Illinois are Trent Smith, Tyler Hewitt and Annabella Warren."


class _CountingTool(Tool):
    def __init__(self, on_execute: Callable[[int], None] | None = None) -> None:
        self.executions = 0
        self._on_execute = on_execute

    @property
    def name(self) -> str:
        return "run_query"

    @property
    def short_description(self) -> str:
        return "Runs a query"

    @property
    def description(self) -> str:
        return "Runs a query and returns its rows"

    @property
    def path(self) -> str:
        return "/toolsets/test/run_query"

    @property
    def parameters(self) -> list[ToolParameter]:
        return [ToolParameter(name="sql", type=ParameterType.STRING, description="query")]

    async def execute(self, **kwargs: object) -> ToolOutput:
        self.executions += 1
        if self._on_execute is not None:
            self._on_execute(self.executions)
        return ToolOutput(success=True, data="Trent Smith | Tyler Hewitt | Annabella Warren")


def _build(
    transport: ScriptedTransport,
    tool: _CountingTool,
    *,
    max_turns: int,
    cancellation_token: CancellationToken | None = None,
    extra_tools: tuple[Tool, ...] = (),
    loop: LoopStrategy | None = None,
) -> Agent:
    registry = ToolRegistry()
    for registered in (tool, *extra_tools):
        registry.register_tool(registered)
    transports = TransportRegistry()
    transports.register("scripted", lambda: transport)
    spec = AgentSpec(
        name="agent-under-test",
        system_prompt="You are a helpful assistant.",
        model=ModelSpec(provider="scripted", model="scripted-model"),
        loop=loop or ReActLoop(),
        max_turns=max_turns,
    )
    runtime = AgentRuntime(
        transport_registry=transports, tool_registry=registry, cancellation_token=cancellation_token,
    )
    return Agent(spec, runtime)


def _tool_turn(text: str = "", call_id: str = "c") -> ScriptedStep:
    call = ToolCall(id=call_id, name="run_query", arguments={"sql": "SELECT 1"})
    return ScriptedStep(message=AssistantMessage(content=text, tool_calls=[call]))


def _tool_turns(max_turns: int) -> list[ScriptedStep]:
    """`max_turns` tool turns, the last one narrating before its call."""
    return [_tool_turn(call_id=f"c{i}") for i in range(max_turns - 1)] + [
        _tool_turn(_NARRATION, call_id="last"),
    ]


_GOAL = Goal(description="List the members who grew up in Illinois")


async def _unanswered_tool_calls(agent: Agent) -> list[str]:
    messages = await agent.context.messages()
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    return [
        call.id
        for m in messages if isinstance(m, AssistantMessage)
        for call in m.tool_calls or [] if call.id not in answered
    ]


class TestFinalAnswerTurn:
    async def test_answers_from_the_last_tool_results_instead_of_returning_narration(self) -> None:
        transport = ScriptedTransport(script=[
            *_tool_turns(3),
            ScriptedStep(message=AssistantMessage(content=_ANSWER)),
        ])
        tool = _CountingTool()

        result = await _build(transport, tool, max_turns=3).run(_GOAL)

        assert result.success is True
        assert result.error is None
        assert result.output == _ANSWER
        assert tool.executions == 3

    async def test_one_extra_call_carries_the_instruction_and_the_tool_list(self) -> None:
        transport = ScriptedTransport(script=[
            *_tool_turns(3),
            ScriptedStep(message=AssistantMessage(content=_ANSWER)),
        ])

        await _build(transport, _CountingTool(), max_turns=3).run(_GOAL)

        assert len(transport.calls) == 4
        final_call = transport.calls[-1]
        carrier = final_call["messages"][-1]
        assert isinstance(carrier, ToolMessage)
        assert carrier.tool_call_id == "last"
        assert carrier.step_footer.startswith("\n\n[loop: step 3/3")
        assert "maximum number of steps" in carrier.step_footer
        assert "Do not call any more tools" in carrier.step_footer
        # A cut-short run still hands over the deliverable it was asked for, not a refusal.
        assert "still produce your best version of it" in carrier.step_footer
        # Labelled unfinished only where it is, not wholesale (a finished, checked deliverable is not "partial").
        assert "if any of it is unfinished or unchecked, say which part" in carrier.step_footer
        # Still sent: providers reject tool history without tool definitions.
        assert [schema.name for schema in final_call["tools"]] == ["run_query"]
        assert final_call["tool_choice"] == "none"
        assert [call["tool_choice"] for call in transport.calls[:-1]] == [None, None, None]

    async def test_a_streamed_final_turn_also_asks_for_no_tool_calls(self) -> None:
        transport = ScriptedTransport(script=[
            *_tool_turns(2),
            ScriptedStep(message=AssistantMessage(content=_ANSWER), text_chunks=[_ANSWER]),
        ])
        agent = _build(transport, _CountingTool(), max_turns=2)

        _ = [event async for event in agent.stream(_GOAL)]

        assert [call["tool_choice"] for call in transport.calls] == [None, None, "none"]

    async def test_the_instruction_never_poses_as_the_user_after_tool_output(self) -> None:
        # Azure OpenAI's content filter rejects an imperative user message
        # right after tool results, which turned this turn into a 400.
        transport = ScriptedTransport(script=[
            *_tool_turns(3),
            ScriptedStep(message=AssistantMessage(content=_ANSWER)),
        ])
        agent = _build(transport, _CountingTool(), max_turns=3)

        await agent.run(_GOAL)

        final_messages = transport.calls[-1]["messages"]
        assert not any(isinstance(m, UserMessage) and m.injected for m in final_messages)
        stored = await agent.context.messages()
        assert not any(isinstance(m, UserMessage) and m.injected for m in stored)
        stored_result = next(m for m in stored if isinstance(m, ToolMessage) and m.tool_call_id == "last")
        assert "maximum number of steps" not in stored_result.step_footer

    async def test_without_a_tool_result_last_the_instruction_goes_in_the_system_prompt(self) -> None:
        """No tool result to hang the footer on, so the note must not be sent
        as the user either: `add_loop_note`'s own docstring says an
        instruction posing as the user after tool output reads as a prompt
        attack, and a `SystemMessage` among the messages is refused outright
        by Anthropic's Messages API. The system prompt is the one channel
        every transport accepts."""
        async def always_critique(_turn: object) -> str:
            return "Self-critique: try a narrower query."

        transport = ScriptedTransport(script=[
            *_tool_turns(2),
            ScriptedStep(message=AssistantMessage(content=_ANSWER)),
        ])
        agent = _build(transport, _CountingTool(), max_turns=2, loop=ReflexionLoop(always_critique))

        result = await agent.run(_GOAL)

        assert result.output == _ANSWER
        final_call = transport.calls[-1]
        assert "maximum number of steps" in final_call["system"]
        # Not smuggled back in as a message on any channel.
        for message in final_call["messages"]:
            assert "maximum number of steps" not in str(getattr(message, "content", ""))
            assert not isinstance(message, SystemMessage)
        stored = await agent.context.messages()
        assert not any("maximum number of steps" in str(getattr(m, "content", "")) for m in stored)

    async def test_tool_calls_in_the_final_turn_are_not_executed(self) -> None:
        transport = ScriptedTransport(script=[*_tool_turns(3), _tool_turn(call_id="ignored")])
        tool = _CountingTool()
        agent = _build(transport, tool, max_turns=3)

        result = await agent.run(_GOAL)

        assert tool.executions == 3
        # Falls back to the degraded tail: the narration is all there is.
        assert result.success is True
        assert result.output == _NARRATION
        # The saved history must stay valid to send to a provider again.
        assert await _unanswered_tool_calls(agent) == []

    async def test_text_before_a_dropped_call_is_not_the_answer(self) -> None:
        # A model that ignores "no more tools" says what it will look up next
        # and calls a tool; that sentence is not an answer to the question.
        reply = "I'll check the late-July call record for the exact search-route tuning settings."
        transport = ScriptedTransport(script=[
            _tool_turn(call_id="a"),
            _tool_turn(call_id="b"),
            ScriptedStep(message=AssistantMessage(content=reply, tool_calls=[
                ToolCall(id="ignored", name="run_query", arguments={"sql": "SELECT 2"}),
            ]), text_chunks=[reply]),
        ])
        tool = _CountingTool()
        agent = _build(transport, tool, max_turns=2)

        _ = [event async for event in agent.stream(_GOAL)]

        result = agent.last_stream_result
        assert tool.executions == 2
        assert result.output != reply
        # The same tail as an empty final reply: what it gathered, flagged as cut short (BUDGETEND).
        assert result.success is True and result.truncated_by == "turns"
        assert "step limit" in result.output
        assert await _unanswered_tool_calls(agent) == []

    async def test_a_run_ending_call_in_the_final_turn_still_ends_the_run(self) -> None:
        transport = ScriptedTransport(script=[
            *_tool_turns(2),
            ScriptedStep(message=AssistantMessage(tool_calls=[
                ToolCall(id="done", name="task_complete", arguments={"output": _ANSWER}),
            ])),
        ])
        tool = _CountingTool()

        result = await _build(transport, tool, max_turns=2, extra_tools=(TaskCompleteTool(),)).run(_GOAL)

        assert tool.executions == 2
        assert result.success is True
        assert result.output == _ANSWER

    async def test_a_failed_final_call_falls_back_instead_of_failing_the_run(self) -> None:
        transport = ScriptedTransport(script=[
            *_tool_turns(3),
            ScriptedStep(error=RuntimeError("provider unavailable")),
        ])

        result = await _build(transport, _CountingTool(), max_turns=3).run(_GOAL)

        assert result.success is True
        assert result.error is None
        assert result.output == _NARRATION

    async def test_an_empty_final_reply_falls_back(self) -> None:
        transport = ScriptedTransport(script=[
            _tool_turn(call_id="a"),
            _tool_turn(call_id="b"),
            ScriptedStep(message=AssistantMessage(content="   ")),
        ])

        result = await _build(transport, _CountingTool(), max_turns=2).run(_GOAL)

        assert result.success is True and result.truncated_by == "turns"
        assert "step limit" in result.output

    async def test_no_final_turn_when_the_last_turn_did_not_call_tools(self) -> None:
        partial = "Here is the first part of a long answer that was cut off at the output limit"
        transport = ScriptedTransport(script=[
            _tool_turn(call_id="a"),
            ScriptedStep(message=AssistantMessage(content=partial, truncated=True)),
        ])

        result = await _build(transport, _CountingTool(), max_turns=2).run(_GOAL)

        assert len(transport.calls) == 2
        # P4.17 UX-6: a reply still cut when the turns ran out says so.
        assert result.output == shortened(partial)

    async def test_cancellation_before_the_final_turn_ends_the_run_as_cancelled(self) -> None:
        token = CancellationToken()
        tool = _CountingTool(on_execute=lambda n: token.cancel() if n == 3 else None)
        transport = ScriptedTransport(script=[
            *_tool_turns(3),
            ScriptedStep(message=AssistantMessage(content=_ANSWER)),
        ])

        result = await _build(transport, tool, max_turns=3, cancellation_token=token).run(_GOAL)

        assert result.cancelled is True
        assert len(transport.calls) == 3

    async def test_the_final_answer_streams_like_any_answer(self) -> None:
        transport = ScriptedTransport(script=[
            *_tool_turns(2),
            ScriptedStep(
                message=AssistantMessage(content=_ANSWER),
                text_chunks=["The members who grew up in Illinois are ", "Trent Smith, Tyler Hewitt and Annabella Warren."],
            ),
        ])
        agent = _build(transport, _CountingTool(), max_turns=2)

        events = [event async for event in agent.stream(_GOAL)]

        deltas = [e.payload.get("delta") for e in events if e.event_type == EventType.TEXT_MESSAGE_CONTENT]
        assert "".join(deltas) == _ANSWER
        assert agent.last_stream_result.output == _ANSWER


class TestDeadlineWarningInARun:
    async def test_runs_without_task_complete_are_asked_for_a_plain_answer(self) -> None:
        transport = ScriptedTransport(script=[
            *_tool_turns(4),
            ScriptedStep(message=AssistantMessage(content=_ANSWER)),
        ])

        await _build(transport, _CountingTool(), max_turns=4).run(_GOAL)

        warned = [
            call for call in transport.calls
            if "last tool round" in getattr(call["messages"][-1], "step_footer", "")
        ]
        assert len(warned) == 1
        assert warned[0] is transport.calls[2]
        assert isinstance(warned[0]["messages"][-1], ToolMessage)
        warning = warned[0]["messages"][-1].step_footer
        assert "task_complete" not in warning
        assert "reply with your final answer as plain text" in warning


class TestBudgetStop:
    """BUDGETEND: the legacy loop's PRE_TURN budget guard ends the run on one answer-only turn, never a failure."""

    async def test_a_turn_the_budget_refuses_answers_from_what_was_gathered(self) -> None:
        from app.agent_loop_lib.modules.providers.budget.tracker import BudgetTracker
        from harness_core.kernel.core.responses import TokenUsage

        spent = _tool_turn(call_id="a")
        transport = ScriptedTransport(script=[
            ScriptedStep(message=spent.message, usage=TokenUsage(input_tokens=500, output_tokens=10)),
            ScriptedStep(message=AssistantMessage(content=_ANSWER), text_chunks=[_ANSWER]),
        ])
        tool = _CountingTool()
        registry = ToolRegistry()
        registry.register_tool(tool)
        transports = TransportRegistry()
        transports.register("scripted", lambda: transport)
        spec = AgentSpec(
            name="agent-under-test", system_prompt="You are a helpful assistant.",
            model=ModelSpec(provider="scripted", model="scripted-model"), loop=ReActLoop(), max_turns=8,
        )
        runtime = AgentRuntime(
            transport_registry=transports, tool_registry=registry, budget=BudgetTracker(max_input_tokens=100),
        )
        result = await Agent(spec, runtime).run(_GOAL)
        assert result.success is True and result.truncated_by == "budget"
        assert result.output == _ANSWER
        assert tool.executions == 1
        assert transport.calls[-1]["tool_choice"] == "none"
        assert "spending limit" in transport.calls[-1]["messages"][-1].step_footer
