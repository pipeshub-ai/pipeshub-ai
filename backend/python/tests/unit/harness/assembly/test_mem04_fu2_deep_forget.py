"""MEM04-FU-2 (ADR-MEM-04): deep mode can forget. Its coordinator, the agent the person talks to, is offered
``forget_memory`` beside its coordination tools when the run's pin grants a memory write; it is never a domain a plan
hands to a sub-agent, nor in the pool a sub-agent with no tools of its own is given."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.deep import planning_message, sub_agent_pool
from harness_core.contracts import validate_contract
from harness_core.contracts.generated.run_spec import RunSpec
from harness_core.memories.forget_tool import FORGET_MEMORY_TOOL
from harness_core.memories.memory import InMemoryMemorySource
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

COORDINATOR = ["create_plan", "critique_plan", "spawn_agent", "verify_result", "internaltools__ask_user_question"]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    with w.deployment():
        yield


def _spec(scopes: tuple[str, ...]) -> RunSpec:
    raw = w.pinned_spec(tool_ids=[], max_children=w.DEEP_CHILDREN).model_dump(by_alias=True, exclude_none=True)
    raw["extensions"]["x.pipeshub"]["memory"] = {"recalled": [], "writeScopes": list(scopes)}
    return validate_contract(RunSpec, raw)


async def _deep_turn_one(scopes: tuple[str, ...]) -> tuple[Any, list[str]]:
    from harness_core.kernel.durable.ports import ModelCall
    from harness_core.kernel.durable.slots import PRE_RUN_SLOT_PREFIX
    from harness_core.kernel.fold import RunState

    query = "Forget my badge number."
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    claim = w.claim(_spec(scopes), query=query, chat_mode="deep")
    source = InMemoryMemorySource([], write_scopes=scopes, run_id="run-1")
    runtime = await PipesHubRuntimeAssembler(w.Services(agent=w.agent_doc()), model_factory=w.model_factory(port)).build(
        dataclasses.replace(claim, memories=source)
    )
    slots: dict[str, Any] = {}
    for step in runtime.pre_run:
        slots[PRE_RUN_SLOT_PREFIX + step.key] = await step.run(query)
    assert slots["pre_run.goal"]["loopKind"] == "orchestrator"
    shaped = await runtime.shaper.shape(ModelCall([], None, None, slots), 1, RunState(run_id="run-1", slots=slots))
    return runtime, [t.name for t in shaped.tools or []]


async def test_mem04_fu2_the_deep_coordinator_is_offered_forget_memory() -> None:
    runtime, offered = await _deep_turn_one(("session", "user"))
    try:
        assert offered == [*COORDINATOR, FORGET_MEMORY_TOOL]
        assert runtime.tools.describe(FORGET_MEMORY_TOOL) is not None
    finally:
        await runtime.close()


async def test_mem04_fu2_a_deep_run_with_no_personal_scope_is_not() -> None:
    """The coordinator holds it only where its run offers it: an agent scope alone grants no forget."""
    runtime, offered = await _deep_turn_one(("agent",))
    try:
        assert offered == COORDINATOR
    finally:
        await runtime.close()


def test_mem04_fu2_forget_memory_is_never_a_sub_agent_domain() -> None:
    from harness_core.memories.forget_tool import ForgetMemoryTool
    from harness_core.tools.registry import ToolRegistry

    registry = ToolRegistry()
    source = InMemoryMemorySource([], write_scopes=("user",), run_id="run-1")
    registry.register_tool(ForgetMemoryTool(source, tool_id="pipeshub@memory/forget_memory"))
    assert FORGET_MEMORY_TOOL not in planning_message(registry)
    assert sub_agent_pool(["jira__search_issues", FORGET_MEMORY_TOOL, "remember", "spawn_agent"]) == [
        "jira__search_issues", "remember"]


def test_mem04_fu2_an_explicit_tools_grant_never_gives_a_sub_agent_forget_memory() -> None:
    """A ``spawn_agent`` naming ``forget_memory`` in ``tools`` still yields a child without it (the default pool
    already did); the coordinator keeps it, and the child keeps its other named tools."""
    from app.harness.assembly.deep import define_sub_agent

    class Registry:
        def expand_tool_names(self, names: list[str]) -> list[str]:
            return list(names)

        def resolve_by_name(self, name: str) -> None:
            return None

        def has(self, name: str) -> bool:
            return False

    pool = sub_agent_pool(["search", FORGET_MEMORY_TOOL])
    explicit = define_sub_agent(Registry(), pool, {"role": "r", "tools": ["search", FORGET_MEMORY_TOOL]})  # type: ignore[arg-type]
    assert explicit.tool_names == ("search",)
    only = define_sub_agent(Registry(), pool, {"role": "r", "tools": [FORGET_MEMORY_TOOL]})  # type: ignore[arg-type]
    assert FORGET_MEMORY_TOOL not in only.tool_names
