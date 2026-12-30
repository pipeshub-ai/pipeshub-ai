"""`tool_preloading.rendered_pointers`: the pointer part ("may also be relevant") a run's preloading rendered, as it
stands in the run's prompt section, read from the run's scope. A real `Agent` runs with the middleware on its runtime's hooks; a PRE_MODEL
interceptor reads the value from its call's scope on every model call. It is the run's own on its first model call, a
child run never sees its parent's, a later or resumed run on the same task never sees an earlier run's, and a run that
renders no pointers reads None."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.types import Goal, ToolCall
from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.hooks.middleware.builtin.tool_preloading import (
    rendered_pointers,
    tool_preloading,
)
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.builtin.coordination.spawn_agent import SpawnAgentTool
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agent_loop_lib.transport.registry import TransportRegistry
from tests.unit.agent_loop_lib.hooks.middleware.builtin.test_tool_preloading import (
    _registry_with_jira_and_slack,
    _run,
    _SimpleTool,
)
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

if TYPE_CHECKING:
    from app.agent_loop_lib.hooks.middleware.context import ModelCallContext

pytestmark = pytest.mark.asyncio

POINTER = (
    "The following toolset(s) may also be relevant — call fetch_tools(toolset) if one turns out to apply:\n"
    "- jira: Jira issue tracking."
)


class Reading(ScriptedTransport):
    """Notes the system prompt on every model call."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str | None] = []
        self.systems: list[str] = []

    def _note(self, kwargs: dict[str, Any]) -> None:
        self.systems.append(str(kwargs.get("system") or ""))

    async def complete(self, *args: Any, **kwargs: Any):  # noqa: ANN201, ANN401
        self._note({**dict(zip(("messages", "tools", "system"), args)), **kwargs})
        return await super().complete(*args, **kwargs)

    def stream(self, *args: Any, **kwargs: Any):  # noqa: ANN201, ANN401
        self._note({**dict(zip(("messages", "tools", "system"), args)), **kwargs})
        return super().stream(*args, **kwargs)


class World:
    """One runtime, `tool_preloading` on its hooks (a pointer band only), a `jira` toolset the parent's goal points at."""

    def __init__(self, *, with_preloading: bool = True) -> None:
        self.transports = {name: Reading() for name in ("parent", "child")}
        registry = ToolRegistry()
        registry.register_tool(_SimpleTool("jira_create_issue", "Create issue in Jira for bug tracking"))
        registry.register_tool(SpawnAgentTool())
        registry.register_toolset("jira", "Jira issue tracking.", ["jira_create_issue"])
        transports = TransportRegistry()
        for name, transport in self.transports.items():
            transports.register(name, lambda t=transport: t)
        self.runtime = AgentRuntime(transport_registry=transports, tool_registry=registry, spec_factory=self._spec)
        if with_preloading:
            self.runtime.hooks.on(HookEvent.PRE_AGENT).use(tool_preloading(preload_threshold=0.99, mention_threshold=0.1))
        self.runtime.hooks.on(HookEvent.PRE_MODEL).use(self._read)

    async def _read(self, ctx: ModelCallContext, next_fn) -> None:
        """A model-call interceptor: what it reads is the value of the run that makes this call."""
        assert ctx.scope is not None
        self.transports[ctx.scope.run.spec.name].seen.append(rendered_pointers(ctx.scope.run))
        await next_fn()

    def _spec(self, role: str, **overrides: Any) -> AgentSpec:  # noqa: ANN401
        return _spec(role)

    def agent(self, role: str = "parent") -> Agent:
        return Agent(_spec(role), self.runtime)


def _spec(role: str) -> AgentSpec:
    return AgentSpec(
        name=role, system_prompt=f"You are {role}.",
        # The child's grant has no jira tool: its own preloading renders no pointers.
        tool_names=["spawn_agent", "jira_create_issue"] if role == "parent" else ["spawn_agent"],
        tool_disclosure="lazy",
        model=ModelSpec(provider=role, model="m"), loop=ReActLoop(), max_turns=4,
    )


async def test_the_first_model_call_of_the_run_reads_the_pointers_it_rendered() -> None:
    w = World()
    w.transports["parent"].add_text("done")
    await w.agent().run(Goal(description="jira bug report"))
    assert w.transports["parent"].seen[0] == POINTER
    assert POINTER in w.transports["parent"].systems[0], "the recorded text is the prompt's own bytes"


@pytest.mark.parametrize("content", [None, "Use the jira tools for tickets."])
async def test_a_section_removed_or_replaced_between_turns_reads_none_from_then_on(content: str | None) -> None:
    """Preloading renders once, before the first turn; the next prompt no longer has the text, so no reader may be told it does."""
    w = World()
    agent = w.agent()

    async def change(ctx: object, next_fn) -> None:
        agent.set_prompt_section("preloaded_tools", content)
        await next_fn()

    w.runtime.hooks.on(HookEvent.POST_TOOL_USE).use(change)
    w.transports["parent"].add_tool_call(ToolCall(id="c1", name="jira_create_issue", arguments={})).add_text("done")
    await agent.run(Goal(description="jira bug report"))
    assert w.transports["parent"].seen == [POINTER, None]
    assert [POINTER in system for system in w.transports["parent"].systems] == [True, False], "what is read matches each prompt"


async def test_a_section_that_gains_text_between_turns_still_reads_its_pointers() -> None:
    ctx = await _run(_registry_with_jira_and_slack(), preload_threshold=0.99, mention_threshold=0.1)
    before = rendered_pointers(ctx.scope)
    ctx.scope.extra_prompt_sections["preloaded_tools"] += "\n\nOne more line."
    assert before and rendered_pointers(ctx.scope) == before


async def test_a_run_that_renders_no_pointers_reads_none() -> None:
    w = World()
    w.transports["parent"].add_text("done")
    await w.agent().run(Goal(description="something unrelated to any tool"))
    assert w.transports["parent"].seen == [None]


async def test_a_resumed_run_never_reads_the_pointers_of_the_run_before_it() -> None:
    """`Agent.resume` re-enters `run(_skip_start=True)` on the same task: PRE_AGENT does not run, and the prompt is built
    from a fresh scope with no preload section, so the resumed run's calls must read None, not the earlier run's text."""
    w = World()
    w.transports["parent"].add_text("done").add_text("done")
    agent = w.agent()
    await agent.run(Goal(description="jira bug report"))
    await agent.run(Goal(description="jira bug report"), _skip_start=True)
    assert w.transports["parent"].seen == [POINTER, None]
    assert POINTER not in w.transports["parent"].systems[1], "the resumed prompt has no pointer section to match"


async def test_a_later_run_on_the_same_task_never_reads_an_earlier_runs_pointers() -> None:
    w = World()
    w.transports["parent"].add_text("done").add_text("done")
    agent = w.agent()
    await agent.run(Goal(description="jira bug report"))
    await w.agent().run(Goal(description="something unrelated to any tool"))
    assert w.transports["parent"].seen == [POINTER, None]


async def test_a_child_run_never_reads_its_parents_pointers() -> None:
    w = World()
    spawn = ToolCall(id="c1", name="spawn_agent", arguments={"role": "child", "goal": "summarise the notes",
                                                             "reasoning": "independent"})
    w.transports["parent"].add_tool_call(spawn).add_text("done")
    w.transports["child"].add_text("child done")
    await w.agent().run(Goal(description="jira bug report"))
    assert w.transports["parent"].seen[0] == POINTER
    assert w.transports["child"].seen and set(w.transports["child"].seen) == {None}
    assert all(POINTER not in system for system in w.transports["child"].systems)


async def test_a_later_run_that_preloads_nothing_never_reads_an_earlier_runs_pointers() -> None:
    """A run whose preloading returns early (an eager grant: nothing to preload) still clears what the last run left."""
    w = World()
    w.transports["parent"].add_text("done").add_text("done")
    await w.agent().run(Goal(description="jira bug report"))
    eager = _spec("parent").model_copy(update={"tool_disclosure": "eager"})
    await Agent(eager, w.runtime).run(Goal(description="jira bug report"))
    assert w.transports["parent"].seen == [POINTER, None]


async def test_a_section_with_only_loaded_toolsets_records_no_pointers() -> None:
    ctx = await _run(_registry_with_jira_and_slack(), preload_threshold=0.5, mention_threshold=0.1)
    assert "already been loaded" in ctx.scope.extra_prompt_sections["preloaded_tools"]
    assert rendered_pointers(ctx.scope) is None


async def test_the_recorded_pointers_are_the_end_of_the_section_and_never_the_loaded_part() -> None:
    ctx = await _run(_registry_with_jira_and_slack(), preload_threshold=0.99, mention_threshold=0.1)
    section, recorded = ctx.scope.extra_prompt_sections["preloaded_tools"], rendered_pointers(ctx.scope)
    assert recorded and section.endswith(recorded) and "already been loaded" not in recorded
