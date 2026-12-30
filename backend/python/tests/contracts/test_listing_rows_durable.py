"""The product's durable run, real assembler and hooks: a tool that pages is told what the loop will cut its
result to, with the context compiler off (the default) as with it on."""

from __future__ import annotations

import dataclasses

import pytest

from app.agent_loop_lib.core.messages import ToolCall
from app.agent_loop_lib.tools.base import Tag
from harness_core.context.results import batch_result_cap, running_result_cap
from harness_core.tools import toolset
from tests.contracts import golden_support
from tests.contracts.scenarios import Scenario
from tests.contracts.test_durable_goldens import run_durably

pytestmark = pytest.mark.usefixtures("flow_guard_off")


@pytest.mark.parametrize("compiler_flag", [None, "true"])
async def test_a_read_tool_is_told_the_cap_of_the_runs_window(
    monkeypatch: pytest.MonkeyPatch, compiler_flag: str | None,
) -> None:
    if compiler_flag:
        monkeypatch.setenv("HARNESS_CONTEXT_COMPILER", compiler_flag)
    else:
        monkeypatch.delenv("HARNESS_CONTEXT_COMPILER", raising=False)
    said: list[int | None] = []
    original = golden_support.GoldenDocs.lookup_ticket

    async def lookup_ticket(self: object, ticket_id: str) -> str:
        said.append(running_result_cap(None))
        return "found"

    meta = original._agent_tool_meta
    lookup_ticket._agent_tool_meta = dataclasses.replace(meta, tags=[Tag(key="effect", value="read")])
    monkeypatch.setattr(golden_support.GoldenDocs, "lookup_ticket", lookup_ticket)
    # The builder keeps each class's tool metadata for the life of the process.
    monkeypatch.delitem(toolset._TOOL_ATTR_CACHE, golden_support.GoldenDocs, raising=False)
    monkeypatch.setattr(toolset, "_TOOL_ATTR_CACHE", dict(toolset._TOOL_ATTR_CACHE))

    def script(transport: object) -> None:
        transport.add_tool_calls([
            ToolCall(id=f"c{i}", name="goldendocs__lookup_ticket", arguments={"ticket_id": f"T{i}"}) for i in range(2)
        ])
        transport.add_text("done")

    await run_durably(Scenario("caps", "agent", "quick", "Look up two tickets", script), context_length=32_000)

    assert said == [batch_result_cap(2, 32_000)] * 2
