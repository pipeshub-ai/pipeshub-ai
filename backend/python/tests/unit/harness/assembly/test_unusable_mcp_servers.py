"""An MCP server the edition says an agent may not use is left out of its harness runs as if it were never attached, as
the chat leaves it out: not granted at admission, and gone from a run whose pin still names it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.agent_loop.mcp_tool_loader import MCPToolProvider
from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.tool_environment import (
    ToolEnvironment,
    build_tool_environment,
)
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


@pytest.mark.parametrize("whole", [False, True], ids=["named-tools", "all-tools"])
@pytest.mark.parametrize("service_account", [False, True], ids=["person", "service-account"])
@pytest.mark.parametrize("left_out", [False, True], ids=["usable", "left-out"])
async def test_a_run_goes_on_without_a_server_it_may_not_use_and_says_nothing_of_it(
    *, left_out: bool, service_account: bool, whole: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = AsyncMock(return_value=frozenset({w.MCP} if left_out else ()))
    monkeypatch.setattr("app.edition_config.unusable_agent_mcp_server_ids", asked)
    services = w.Services(w.agent_doc(isServiceAccount=service_account, createdBy="creator-key"))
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
    envs: list[ToolEnvironment] = []

    async def environment(*args: Any) -> ToolEnvironment:  # noqa: ANN401
        envs.append(await build_tool_environment(*args))
        return envs[-1]

    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    spec = w.pinned_spec(tool_ids=[], whole=[w.MCP]) if whole else w.pinned_spec(tool_ids=[LIST_PRS], mcp=[w.MCP])

    runtime = await PipesHubRuntimeAssembler(
        services, model_factory=w.model_factory(port), environment_factory=environment,
    ).build(w.claim(spec))

    assert runtime.tools is not None
    found = await runtime.tools.execute(
        ToolCall(id="c1", name="search_tools", arguments={"query": "github pull requests"}),
        ToolContext("run-1", w.ORG, "t1.0", "att-1", "k"),
    )
    assert found.status == "ok"
    assert listed == ([] if left_out else [w.MCP])
    assert ("list_prs" in str(found.content)) is not left_out, "no stand-in asks the person to connect it"
    assert envs[0].unavailable == (), "no notice names it"
    assert asked.await_args is not None
    assert asked.await_args.kwargs["agent"]["_key"] == w.AGENT
    assert bool(asked.await_args.kwargs["agent"]["isServiceAccount"]) is service_account


async def test_a_server_it_may_not_use_that_lost_its_granted_tools_does_not_fail_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.edition_config.unusable_agent_mcp_server_ids", AsyncMock(return_value=frozenset({w.MCP}))
    )
    agent = w.agent_doc()
    server = next(s for s in agent["mcpServers"] if s["instanceId"] == w.MCP)
    server["tools"] = [tool for tool in server["tools"] if tool["name"] != "list_prs"]
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))

    runtime = await PipesHubRuntimeAssembler(w.Services(agent), model_factory=w.model_factory(port)).build(
        w.claim(w.pinned_spec(tool_ids=[LIST_PRS], mcp=[w.MCP]))
    )

    assert runtime.tools is not None
