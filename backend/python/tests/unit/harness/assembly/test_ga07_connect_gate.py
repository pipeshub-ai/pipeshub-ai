"""GA-07 (G-12): the assembled run tells its kernel which calls wait for their item to be connected.

Over ``PipesHubRuntimeAssembler`` with the assembly test world: a run granted a Jira toolset and an MCP server,
each unconnected for the run's owner, then connected. The gate is assembled per attempt, so the attempt after
the owner connects finds nothing to wait on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.needs_authentication import UnconnectedMcpTool
from app.harness.assembly.tool_environment import UnavailableItem
from app.harness.assembly.tool_sources import McpSource
from app.harness.credentials.connect import CatalogConnectGate, declined_text
from harness_core.contracts import validate_contract
from harness_core.contracts.generated.run_spec import RunSpec
from harness_core.interactions.connect import ConnectGate, ConnectNeed
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable import ToolContext
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from harness_core.tools.registry import ToolRegistry

from . import world as w
from .test_assembler import JIRA_SEARCH, MCP_PRS, _build

if TYPE_CHECKING:
    from collections.abc import Iterator

    from harness_core.runtime import AssembledRuntime


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


def _call(name: str) -> ToolCall:
    return ToolCall(id="c", name=name, arguments={})


async def test_ga07_an_unconnected_toolset_and_mcp_server_make_their_calls_wait_on_connect() -> None:
    services = w.Services()
    services.config.answer("/services/toolsets/", lambda _path: None)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("app.agents.mcp.service.is_effective_auth_authenticated", lambda auth: False)
        runtime = await _build(services, tool_ids=[JIRA_SEARCH, MCP_PRS], mcp=[w.MCP])
    gate = runtime.connect
    assert isinstance(gate, ConnectGate)
    jira = gate.need(_call("jira__search_issues"))
    github = gate.need(_call("mcp_github_list_prs"))
    assert jira is not None and (jira.item_kind, jira.instance_id) == ("toolset", w.JIRA)
    assert github is not None and (github.item_kind, github.instance_id) == ("mcp", w.MCP)
    assert jira.item and github.item
    # A platform tool never waits.
    assert gate.need(_call("knowledgegraph__search")) is None


@pytest.mark.parametrize(
    ("saved", "stand_in"),
    [([{"name": "list_prs"}], "mcp_github_list_prs"), ([], "mcp_github_connect")],
    ids=["saved-list", "no-list"],
)
async def test_ga07_an_unconnected_server_granted_whole_leads_to_its_connect_too(
    saved: list[dict[str, str]], stand_in: str,
) -> None:
    server = {"instanceId": w.MCP, "name": "GitHubMCP", "displayName": "GitHub", "typeId": "github", "allTools": True, "tools": saved}

    async def build() -> AssembledRuntime:
        port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
        assembler = PipesHubRuntimeAssembler(w.Services(w.agent_doc(mcpServers=[server])), model_factory=w.model_factory(port))
        return await assembler.build(w.claim(w.pinned_spec(tool_ids=[JIRA_SEARCH], whole=[w.MCP])))

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("app.agents.mcp.service.is_effective_auth_authenticated", lambda auth: False)
        runtime = await build()
    assert stand_in in runtime.tools.names  # type: ignore[attr-defined]
    assert runtime.connect is not None
    need = runtime.connect.need(_call(stand_in))
    assert need is not None and (need.item, need.item_kind, need.instance_id) == ("GitHub", "mcp", w.MCP)
    found = await runtime.tools.execute(
        ToolCall(id="c1", name="search_tools", arguments={"query": "github"}), ToolContext("run-1", w.ORG, "t1.0", "att-1", "k")
    )
    assert stand_in in str(found.content), "a search leads to it"

    connected = await build()
    assert connected.connect is not None and connected.connect.need(_call(stand_in)) is None
    # The call that waited runs again under the same name: the real tool, or an answer that leaves the run going.
    again = await connected.tools.execute(_call(stand_in), ToolContext("run-1", w.ORG, "t2.0", "att-2", "k2"))
    assert again.status == "error"
    assert ("Couldn't reach the MCP server" if saved else "Unknown tool") in str(again.content)

    # A server the agent may not use is not named, connected or not.
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("app.edition_config.unusable_agent_mcp_server_ids", AsyncMock(return_value=frozenset({w.MCP})))
        patched.setattr("app.agents.mcp.service.is_effective_auth_authenticated", lambda auth: False)
        left_out = await build()
    assert not [name for name in left_out.tools.names if name.startswith("mcp_")]  # type: ignore[attr-defined]
    assert left_out.connect is not None and left_out.connect.need(_call(stand_in)) is None


@pytest.mark.parametrize("saved", [[{"name": "list_prs"}, {"name": "gone"}], []], ids=["saved-list", "no-list"])
async def test_ga07_a_childs_unconnected_server_is_listed_by_its_carried_pin(saved: list[dict[str, str]]) -> None:
    server = {"instanceId": w.MCP, "name": "GitHubMCP", "displayName": "GitHub", "typeId": "github", "allTools": True, "tools": saved}
    spec = w.pinned_spec(tool_ids=[JIRA_SEARCH], whole=[w.MCP]).model_dump(by_alias=True, mode="json", exclude_none=True)
    spec["extensions"]["x.pipeshub"]["mcp"][0]["pins"] = {"list_issues": w.DIGEST}
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    assembler = PipesHubRuntimeAssembler(w.Services(w.agent_doc(mcpServers=[server])), model_factory=w.model_factory(port))
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("app.agents.mcp.service.is_effective_auth_authenticated", lambda auth: False)
        runtime = await assembler.build(w.claim(validate_contract(RunSpec, spec)))
    assert [name for name in runtime.tools.names if name.startswith("mcp_")] == ["mcp_github_list_issues"]  # type: ignore[attr-defined]
    assert runtime.connect is not None and runtime.connect.need(_call("mcp_github_list_issues")) is not None


async def test_ga07_an_all_tools_server_keeps_an_approved_tool_its_saved_list_lacks() -> None:
    server = {"instanceId": w.MCP, "name": "GitHubMCP", "displayName": "GitHub", "typeId": "github", "allTools": True, "tools": [{"name": "old"}]}
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    assembler = PipesHubRuntimeAssembler(w.Services(w.agent_doc(mcpServers=[server])), model_factory=w.model_factory(port))
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("app.agents.mcp.service.is_effective_auth_authenticated", lambda auth: False)
        runtime = await assembler.build(w.claim(w.pinned_spec(tool_ids=[JIRA_SEARCH, MCP_PRS], mcp=[w.MCP])))
    assert [name for name in runtime.tools.names if name.startswith("mcp_")] == ["mcp_github_list_prs"]  # type: ignore[attr-defined]


async def test_ga07_of_two_tools_with_one_name_the_connected_one_keeps_it() -> None:
    """Namespace ``a`` with ``b_find`` and namespace ``a_b`` with ``find`` read the same; a request to connect must not hide a tool that runs."""
    name, registry, source = "mcp_a_b_find", ToolRegistry(), McpSource()
    env = MagicMock(unavailable=(UnavailableItem("mcp", "s2", "Second", ((name, "find"), ("mcp_a_b_list", "list"))),))
    runs = UnconnectedMcpTool(instance="s1", server="First", tool="b_find", name=name)

    async def connected(_env: object, _run: object, into: ToolRegistry) -> list:
        into.register_tool(runs)
        return []

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(source, "_load_connected", connected)
        stand_ins = await source.load(env, MagicMock(), registry)
    assert registry.resolve_by_name(name) is runs
    assert [tool.name for tool in stand_ins] == ["mcp_a_b_list"]


async def test_ga07_once_connected_the_next_attempt_has_nothing_to_wait_on() -> None:
    runtime = await _build(w.Services(), tool_ids=[JIRA_SEARCH, MCP_PRS], mcp=[w.MCP])
    assert runtime.connect is not None
    assert runtime.connect.need(_call("jira__search_issues")) is None
    assert runtime.connect.need(_call("mcp_github_list_prs")) is None


def test_ga07_a_declined_connect_tells_the_model_the_call_was_not_made_and_where_to_connect() -> None:
    gate = CatalogConnectGate({"jira__search_issues": ConnectNeed("Jira", "toolset", w.JIRA)})
    text = gate.declined(_call("jira__search_issues"))
    assert text == declined_text("Jira", "toolset")
    assert "was not made" in text and "/workspace/actions" in text
    assert "not called" in gate.declined(_call("other"))
    mcp = declined_text("GitHub", "mcp")
    assert "/workspace/mcp-servers/personal" in mcp
