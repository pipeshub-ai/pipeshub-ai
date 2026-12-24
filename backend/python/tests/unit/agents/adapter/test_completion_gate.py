"""Tests for `app.agents.agent_loop.hooks.completion_gate` — the POST_MODEL
middleware that recovers from empty model responses (no text, no tool
calls). See the module docstring for the full rationale."""

from __future__ import annotations

import pytest

from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.context import RunContext
from app.agent_loop_lib.core.messages import AssistantMessage, ToolCall, UserMessage
from app.agent_loop_lib.core.scope import RunScope, TurnScope
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.hooks.completion_gate import (
    completion_gate,
    is_only_a_promise,
)
from tests.unit.agents.adapter.support.hook_helpers import run_post_model


def _make_context(**overrides) -> AgentContext:
    defaults: dict = {"org_id": "org-1", "user_id": "user-1", "user_email": "u@example.com"}
    defaults.update(overrides)
    return AgentContext(**defaults)


def _turn_scope(tool_names: list[str]) -> TurnScope:
    spec = AgentSpec(
        name="agent-under-test", system_prompt="x", tool_names=tool_names,
        model=ModelSpec(provider="scripted", model="m"),
    )
    run_scope = RunScope(
        identity=RunContext(role_name="agent-under-test", model="m"),
        spec=spec, runtime=AgentRuntime(), goal=Goal(description="g"),
    )
    return TurnScope(run=run_scope, turn_index=0)


class TestCompletionGate:
    async def test_noop_when_tool_calls_present(self) -> None:
        context = _make_context()
        gate = completion_gate(context)
        ctx = await run_post_model(
            gate, AssistantMessage(content=""),
            tool_calls=[ToolCall(id="1", name="run_code", arguments={})],
            scope=_turn_scope(["run_code"]),
        )
        assert ctx.recovery_message is None

    async def test_nudges_on_empty_response(self) -> None:
        context = _make_context()
        gate = completion_gate(context)
        ctx = await run_post_model(gate, AssistantMessage(content=""), scope=_turn_scope([]))
        assert ctx.recovery_message is not None
        assert isinstance(ctx.recovery_message, UserMessage)
        assert ctx.recovery_message.injected is True
        assert context.completion_gate_nudges == 1

    async def test_nudge_is_a_request_not_a_bracketed_system_command(self) -> None:
        # A bracketed "[System: ...]" note mid-run is what the provider content
        # filter rejects; the nudge must read as an ordinary request.
        ctx = await run_post_model(
            completion_gate(_make_context()), AssistantMessage(content=""), scope=_turn_scope([]),
        )
        text = ctx.recovery_message.content
        assert "[System" not in text and not text.startswith("[")
        assert "please" in text.lower()

    async def test_no_nudge_when_text_present(self) -> None:
        context = _make_context()
        gate = completion_gate(context)
        ctx = await run_post_model(
            gate, AssistantMessage(content="The answer is 42."), scope=_turn_scope(["run_code"]),
        )
        assert ctx.recovery_message is None

    async def test_bounded_by_max_nudges(self) -> None:
        context = _make_context()
        gate = completion_gate(context, max_nudges=1)
        scope = _turn_scope(["run_code"])

        first = await run_post_model(gate, AssistantMessage(content=""), scope=scope)
        second = await run_post_model(gate, AssistantMessage(content=""), scope=scope)

        assert first.recovery_message is not None
        assert second.recovery_message is None

    async def test_skips_truncated_response(self) -> None:
        context = _make_context()
        gate = completion_gate(context)
        message = AssistantMessage(content="", truncated=True)
        ctx = await run_post_model(gate, message, scope=_turn_scope(["run_code"]))
        assert ctx.recovery_message is None

    async def test_works_without_a_scope(self) -> None:
        """Empty response nudge fires even without a TurnScope."""
        context = _make_context()
        gate = completion_gate(context)
        ctx = await run_post_model(gate, AssistantMessage(content=""))
        assert ctx.recovery_message is not None

    async def test_no_nudge_without_scope_when_text_present(self) -> None:
        context = _make_context()
        gate = completion_gate(context)
        ctx = await run_post_model(gate, AssistantMessage(content="some text, no tool call"))
        assert ctx.recovery_message is None

    async def test_nudges_when_the_reply_only_promises_a_search(self) -> None:
        context = _make_context()
        message = AssistantMessage(content=_PROMISE)
        gate = completion_gate(context, max_nudges=1)
        ctx = await run_post_model(gate, message, scope=_turn_scope(["web_search"]))
        assert ctx.recovery_message is not None
        assert "no tool was called" in ctx.recovery_message.content
        assert ctx.discard_text is True

        again = await run_post_model(gate, message, scope=_turn_scope(["web_search"]))
        assert again.recovery_message is None

    async def test_a_promise_given_again_after_its_nudge_is_the_answer(self) -> None:
        context = _make_context()
        gate = completion_gate(context)
        scope = _turn_scope(["web_search"])
        message = AssistantMessage(content="I will check the report tomorrow.")
        first = await run_post_model(gate, message, turn_index=0, scope=scope)
        assert first.recovery_message is not None

        again = await run_post_model(gate, message, turn_index=1, scope=scope)
        assert again.recovery_message is None
        assert again.discard_text is False
        assert context.completion_gate_nudges == 1

    @pytest.mark.parametrize("own_run", [True, False])
    async def test_a_later_or_another_runs_promise_is_still_nudged(self, own_run: bool) -> None:
        context = _make_context()
        gate = completion_gate(context)
        message = AssistantMessage(content=_PROMISE)
        scope = _turn_scope(["web_search"])
        await run_post_model(gate, message, turn_index=0, scope=scope)
        # The nudge worked (turn 1 called its tool), or the promise is a sub-agent's: this one is unfinished again.
        ctx = await run_post_model(
            gate, message, turn_index=2 if own_run else 1, scope=scope if own_run else _turn_scope(["web_search"]),
        )
        assert ctx.recovery_message is not None

    async def test_a_promise_next_to_its_tool_call_is_left_alone(self) -> None:
        ctx = await run_post_model(
            completion_gate(_make_context()), AssistantMessage(content=_PROMISE),
            tool_calls=[ToolCall(id="1", name="web_search", arguments={})],
            scope=_turn_scope(["web_search"]),
        )
        assert ctx.recovery_message is None


_PROMISE = (
    "I am searching for information about recent IPO activities, the status of IPOs from last week, "
    "and upcoming unlisted IPOs."
)


@pytest.mark.parametrize("text", [
    _PROMISE,
    "Let me look that up for you.",
    "Sure! I'll check the latest filings. One moment please.",
    "I\u2019m going to search the web for this:",
])
def test_promises(text: str) -> None:
    assert is_only_a_promise(text)


@pytest.mark.parametrize("text", [
    "",
    "The answer is 42.",
    "Let me know if you need anything else.",
    "Let me check. The office is closed on Friday.",
    "I'll look into it. Which quarter do you mean?",
    "I am unable to find any IPOs from last week.",
    "I searched the web and found three IPOs.",
])
def test_not_promises(text: str) -> None:
    assert not is_only_a_promise(text)
