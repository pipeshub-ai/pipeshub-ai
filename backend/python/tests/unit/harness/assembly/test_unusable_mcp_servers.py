"""An MCP server the chat leaves out of a service account's agent is left out of its harness runs too, and the run goes on."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.agent_loop.mcp_tool_loader import MCPToolProvider
from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable import ToolContext
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.unit.harness.assembly import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

LIST_PRS = f"mcp@{w.MCP}/list_prs"


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


@pytest.mark.parametrize("left_out", [False, True], ids=["usable", "left-out"])
async def test_a_service_account_agent_s_run_goes_on_without_a_server_the_chat_leaves_out(
    *, left_out: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = AsyncMock(return_value=frozenset({w.MCP} if left_out else ()))
    monkeypatch.setattr("app.edition_config.unusable_agent_mcp_server_ids", asked)
    services = w.Services(w.agent_doc(isServiceAccount=True, createdBy="creator-key"))
    documents = services.graph.get_document.side_effect
    creator = {"_key": "creator-key", "userId": w.ACTOR, "orgId": w.ORG}
    services.graph.get_document = AsyncMock(
        side_effect=lambda key, coll, *a, **k: creator if coll == "users" else documents(key, coll, *a, **k)
    )
    listed: list[str] = []

    async def discover(_self: MCPToolProvider, server: Any, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        listed.append(server.instance_id)
        return [tool.model_copy() for tool in w.MCP_TOOLS[w.MCP]], None, None

    monkeypatch.setattr(MCPToolProvider, "_discover", discover)
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))

    runtime = await PipesHubRuntimeAssembler(services, model_factory=w.model_factory(port)).build(
        w.claim(w.pinned_spec(tool_ids=[LIST_PRS], mcp=[w.MCP]))
    )

    assert runtime.tools is not None
    found = await runtime.tools.execute(
        ToolCall(id="c1", name="search_tools", arguments={"query": "github pull requests"}),
        ToolContext("run-1", w.ORG, "t1.0", "att-1", "k"),
    )
    assert found.status == "ok", "the run goes on either way"
    assert listed == ([] if left_out else [w.MCP])
    assert asked.await_args is not None
    assert asked.await_args.kwargs["agent"] == {"_key": w.AGENT, "isServiceAccount": True}
