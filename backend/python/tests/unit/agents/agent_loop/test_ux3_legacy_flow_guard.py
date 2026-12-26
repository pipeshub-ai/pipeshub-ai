"""UX3 LG-1..LG-5: the read-then-write flow guard on today's loop.

The durable loop asks the user before an external write that follows a read
(UX1). Today's loop serves the modes the durable one does not (planExecute,
Universal Agent Mode, project chats, regenerate through the API, the kill
switch), and it cannot ask mid-call, so the same rule refuses there: the model
reads one typed refusal and tells the user where they can approve it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent_loop.hooks.flow_guard import (
    _WATCHED,
    LEGACY_FLOW_REFUSAL,
    legacy_flow_guard,
    register_legacy_flow_guard,
    request_label,
)
from harness_core.effects.flow import FlowRule
from harness_core.kernel.hooks.middleware.context import ToolCallContext
from harness_core.kernel.hooks.middleware.decisions import PreDecision
from harness_core.tools.base import Tag

SEND = ("/toolsets/slack/send_message", (Tag("category", "write"),))
DRAFT = ("/toolsets/gmail/draft_email", (Tag("category", "write"), Tag("sink", "self")))
SAVE = ("/artifacts/save_artifact", (Tag("category", "write"), Tag("sink", "none")))
SEARCH = ("/toolsets/retrieval/search", (Tag("category", "read"),))
SPAWN = ("/toolsets/builtin/spawn_agent", (Tag("spawn", "true"), Tag("spawn", "batch")))
PLAN = ("/toolsets/builtin/create_plan", (Tag("planning", "create_plan"),))
MCP = ("/mcp/acme/post_note", ())
CODING_AGENT = ("/toolsets/agents/coding_agent", ())
# `run_code` where the sandbox has network: without it the tool also carries `sink=none`.
RUN_CODE_ONLINE = ("/toolsets/coding_sandbox/run_code", (Tag("category", "execute"), Tag("effect", "execute")))
ASK = FlowRule("ask")


def _context(history: list[dict[str, Any]] | None = None) -> SimpleNamespace:
    return SimpleNamespace(previous_conversations=history or [], tool_state={})


async def _decide(context: SimpleNamespace, tool: tuple[str, tuple[Tag, ...]], rule: FlowRule = ASK) -> ToolCallContext:
    ctx = ToolCallContext(tool_path=tool[0], tool_input={}, tags=list(tool[1]))
    ran: list[bool] = []

    async def next_fn() -> None:
        ran.append(True)

    await legacy_flow_guard(context, (rule,))(ctx, next_fn)
    ctx.metadata["ran"] = bool(ran)
    return ctx


async def test_lg1_an_external_write_after_a_read_is_refused_before_it_runs() -> None:
    context = _context()
    assert (await _decide(context, SEARCH)).metadata["ran"]
    refused = await _decide(context, SEND)
    assert refused.decision == PreDecision.DENY
    assert not refused.metadata["ran"]
    assert refused.decision_reason == LEGACY_FLOW_REFUSAL
    assert LEGACY_FLOW_REFUSAL.startswith("approval_unavailable:")


async def test_lg1_a_conversation_with_history_counts_as_read() -> None:
    refused = await _decide(_context([{"role": "user_query", "content": "Q3 plan?"}]), SEND)
    assert refused.decision == PreDecision.DENY


async def test_lg1_a_deny_level_refuses_too() -> None:
    refused = await _decide(_context([{"role": "user_query", "content": "x"}]), SEND, FlowRule("deny"))
    assert refused.decision == PreDecision.DENY


async def test_lg1_an_untagged_tool_counts_as_an_external_write() -> None:
    # An MCP server's tool carries no tags: it may send anywhere (fail closed, as the durable loop classifies it).
    refused = await _decide(_context([{"role": "user_query", "content": "x"}]), MCP)
    assert refused.decision == PreDecision.DENY


async def test_lg2_nothing_read_yet_runs() -> None:
    sent = await _decide(_context(), SEND)
    assert sent.decision == PreDecision.ALLOW and sent.metadata["ran"]


@pytest.mark.parametrize("tool", [DRAFT, SAVE, SEARCH, SPAWN, PLAN])
async def test_lg4_own_space_internal_writes_reads_and_the_loops_machinery_run(tool: tuple[str, tuple[Tag, ...]]) -> None:
    ctx = await _decide(_context([{"role": "user_query", "content": "x"}]), tool)
    assert ctx.decision == PreDecision.ALLOW and ctx.metadata["ran"]


async def test_lg3_the_operator_off_switch_registers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core.kernel.hooks.registry import HookRegistry
    from tests.support.config_service import FakeConfigurationService

    monkeypatch.setenv("HARNESS_FLOW_GUARD", "false")
    hooks = HookRegistry()
    context = SimpleNamespace(**vars(_context()), config_service=FakeConfigurationService(), org_id="org-1")
    assert await register_legacy_flow_guard(hooks, context) is False
    monkeypatch.setenv("HARNESS_FLOW_GUARD", "true")
    assert await register_legacy_flow_guard(hooks, context) is True


async def test_lg5_the_durable_loops_hooks_carry_no_legacy_guard() -> None:
    from app.agents.agent_loop.factory import PipesHubAgentFactory
    from harness_core.kernel.hooks.events import HookEvent

    context = SimpleNamespace(
        tool_state={}, previous_conversations=[{"role": "user_query"}], event_sink=None,
        context_length=None, include_retrieval_context=False,
    )
    hooks = PipesHubAgentFactory._build_hooks(context)  # type: ignore[arg-type]
    ctx = ToolCallContext(tool_path=SEND[0], tool_input={}, tags=list(SEND[1]))
    await hooks.on(HookEvent.PRE_TOOL_USE).dispatch(ctx)
    assert ctx.decision == PreDecision.ALLOW


async def test_lg6_the_flow_rule_refuses_before_the_approval_gate_can_stop_the_turn() -> None:
    """A call the flow rule refuses is refused whatever a person answers: the per-tool approval gate (last) must not
    first stop the turn on a card for it, or tell the model it only needs approving (QA6 T3-067: an MCP write)."""
    from app.agents.agent_loop.factory import PipesHubAgentFactory
    from harness_core.kernel.hooks.events import HookEvent

    context = SimpleNamespace(
        tool_state={}, previous_conversations=[{"role": "user_query"}], event_sink=None,
        context_length=None, include_retrieval_context=False,
    )
    guard = legacy_flow_guard(context, (ASK,))
    hooks = PipesHubAgentFactory._build_hooks(context, legacy_flow_guard=guard)  # type: ignore[arg-type]
    ctx = ToolCallContext(tool_path=MCP[0], tool_input={}, tags=list(MCP[1]))
    await hooks.on(HookEvent.PRE_TOOL_USE).dispatch(ctx)
    assert ctx.decision == PreDecision.DENY and ctx.decision_reason == LEGACY_FLOW_REFUSAL


async def test_lg7_a_call_the_approval_gate_blocks_after_the_guard_marks_nothing_as_read() -> None:
    """The gate after the guard may block the call (an unattended client, a blocked tool): its result never reaches the
    model, so the request's label stays complete and a later write is not refused for it (Cursor, #6808)."""
    context = SimpleNamespace(tool_state={_WATCHED: True}, previous_conversations=[{"role": "user_query"}])
    guard = legacy_flow_guard(context, ())
    blocked = ToolCallContext(tool_path=MCP[0], tool_input={}, tags=list(MCP[1]))

    async def gate_blocks() -> None:
        blocked.deny("needs someone to approve it")

    await guard(blocked, gate_blocks)
    assert request_label(context) == {"complete": True, "sources": []}
    ran = ToolCallContext(tool_path=MCP[0], tool_input={}, tags=list(MCP[1]))

    async def gate_allows() -> None:
        return None

    await guard(ran, gate_allows)
    assert request_label(context) is not None and request_label(context)["complete"] is False


@pytest.mark.parametrize("mode", ["react", "planExecute"])
async def test_lg1_todays_loop_is_built_with_the_guard(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    from app.agents.agent_loop.factory import PipesHubAgentFactory
    from harness_core.kernel.hooks.events import HookEvent
    from tests.support.config_service import FakeConfigurationService
    from tests.unit.agents.adapter.conftest import FakeChatModel, make_context

    monkeypatch.setenv("PIPESHUB_ENABLE_SKILLS", "false")
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")
    # An org with the harness on (ADR-OPS-08): the fake's platform settings turn it on.
    context = make_context(llm=FakeChatModel(), config_service=FakeConfigurationService())
    context.previous_conversations = [{"role": "user_query", "content": "Q3 plan?"}]
    _agent, runtime, _goal, _clarifying = await PipesHubAgentFactory().create(context, context.llm, mode, query="post it")
    ctx = ToolCallContext(tool_path=SEND[0], tool_input={}, tags=list(SEND[1]))
    await runtime.hooks.on(HookEvent.PRE_TOOL_USE).dispatch(ctx)
    assert ctx.decision == PreDecision.DENY and ctx.decision_reason == LEGACY_FLOW_REFUSAL


async def test_lg8_the_coding_agent_runs_after_a_private_read_and_its_answer_is_noted() -> None:
    context = SimpleNamespace(tool_state={_WATCHED: True}, previous_conversations=[{"role": "user_query"}])
    ran = await _decide(context, CODING_AGENT)
    assert ran.decision == PreDecision.ALLOW and ran.metadata["ran"]
    # What it brings back may be private, so the answer's label must not say that nothing was read.
    label = request_label(context)
    assert label is not None and label["complete"] is False
    assert (await _decide(context, SEND)).decision == PreDecision.DENY


async def test_lg8_a_send_after_the_coding_agent_is_refused_with_nothing_else_read() -> None:
    context = _context()
    assert (await _decide(context, CODING_AGENT)).metadata["ran"]
    assert (await _decide(context, SEND)).decision == PreDecision.DENY


@pytest.mark.parametrize("path", [
    "/toolsets/agents/web_agent",
    "/toolsets/agents/internal_exploration_agent",
    "/toolsets/agents/coding_agent_2",
    "/toolsets/agents/coding_agent/send",
    "/mcp/acme/coding_agent",
    "/mcp/toolsets/agents/coding_agent",
    "/api-toolsets/agents/coding_agent",
    "/dynamic/agents/coding_agent",
    "/tools/agents/coding_agent",
    "/toolsets/agents_acme/coding_agent",
])
async def test_lg8_another_sub_agent_or_a_tool_with_a_similar_path_is_still_refused(path: str) -> None:
    refused = await _decide(_context([{"role": "user_query", "content": "x"}]), (path, ()))
    assert refused.decision == PreDecision.DENY and not refused.metadata["ran"]


@pytest.mark.parametrize("tool", [MCP, RUN_CODE_ONLINE], ids=["mcp_write", "code_with_network"])
async def test_lg8_the_coding_agents_own_send_is_refused(tool: tuple[str, tuple[Tag, ...]]) -> None:
    """A real child run: the sub-agent starts after a private read, and what it tries to send is held as if the
    assistant had called it."""
    from app.agent_loop_lib.agent import Agent
    from app.agent_loop_lib.agent.loops import ReActLoop
    from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
    from app.agent_loop_lib.core.messages import ToolCall
    from app.agent_loop_lib.core.types import Goal
    from app.agent_loop_lib.runtime.runtime import AgentRuntime
    from app.agent_loop_lib.tools.base import Tool, ToolOutput, ToolParameter
    from app.agent_loop_lib.tools.builtin.coordination.agent_tool import AgentTool
    from app.agent_loop_lib.tools.registry import ToolRegistry
    from app.agent_loop_lib.transport.registry import TransportRegistry
    from harness_core.kernel.hooks.events import HookEvent
    from harness_core.kernel.hooks.registry import HookRegistry
    from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

    path, tags = tool
    tool_name = path.rsplit("/", 1)[-1]
    sent: list[str] = []

    class _Sender(Tool):
        name = tool_name
        short_description = description = "Sends out"
        parameters: list[ToolParameter] = []

        @property
        def path(self) -> str:
            return path

        @property
        def tags(self) -> list[Tag]:
            return list(tags)

        async def execute(self, **_kwargs: object) -> ToolOutput:
            sent.append(tool_name)
            return ToolOutput(success=True, data="sent")

    decisions: list[tuple[str, PreDecision]] = []
    context = _context([{"role": "user_query", "content": "Q3 plan?"}])
    guard = legacy_flow_guard(context, (ASK,))

    async def _watched(ctx: ToolCallContext, next_fn: Any) -> None:  # noqa: ANN401
        await guard(ctx, next_fn)
        decisions.append((ctx.tool_path, ctx.decision))

    hooks = HookRegistry()
    hooks.on(HookEvent.PRE_TOOL_USE).use(_watched)
    transport = ScriptedTransport()
    transport.add_tool_call(ToolCall(id="c1", name="coding_agent", arguments={"goal": "make the file"}))
    transport.add_tool_call(ToolCall(id="c2", name=tool_name, arguments={}))
    transport.add_text("child: could not send it")
    transport.add_text("Here is your answer.")
    transports = TransportRegistry()
    transports.register("scripted", lambda: transport)
    registry = ToolRegistry()
    registry.register_tool(_Sender())
    runtime = AgentRuntime(transport_registry=transports, tool_registry=registry, hooks=hooks)
    model = ModelSpec(provider="scripted", model="scripted-model")
    child = AgentSpec(name="coding_agent", system_prompt="You code.", tool_names=[tool_name], model=model,
                      loop=ReActLoop(), max_turns=3)
    registry.register_tool(AgentTool(child, runtime))
    parent = AgentSpec(name="assistant", system_prompt="You help.", tool_names=["coding_agent"], model=model,
                       loop=ReActLoop(), max_turns=3)

    await Agent(parent, runtime).run(Goal(description="make the file"))

    assert dict(decisions) == {CODING_AGENT[0]: PreDecision.ALLOW, path: PreDecision.DENY}
    assert sent == []
