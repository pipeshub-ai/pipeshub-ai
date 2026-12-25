"""R26-LAZY stage (c), ADR-OWD-07 D-LAZY-2: admission lists no MCP server for a worker that lists them at first use.

Node asks for the definition with ``mcpFirstUse`` only while a live worker advertises ``mcp_first_use``. Then a saved
agent's servers grant their attached tools unpinned, its ``allTools`` servers and the default chat's are granted whole
(``atFirstUse``), and under an edition's approval gate the stored approvals are pinned: none of them lists a server. Without it (an
older worker during a rolling deploy) admission lists and pins as before.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.run_definition import ASSISTANT_AGENT_KEY
from tests.support.agent_versions import versions_beside
from tests.support.bound_org import bind_test_org
from tests.support.mcp_tool_admission import (  # noqa: F401 - the fixtures, used by name
    mcp_approvals_open,
    mcp_approvals_required,
)
from tests.unit.agents import test_assist1_assistant_definition as assist
from tests.unit.agents import test_run_definition as saved

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    yield from bind_test_org("org-1")


@pytest.fixture(autouse=True)
def _agent_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    versions_beside(monkeypatch, "app.api.routes.agent")


async def _saved(
    *, first_use: bool, hub: bool = True, servers: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], AsyncMock]:
    from app.api.routes.agent import get_agent_run_definition

    agent = saved._agent() if servers is None else {**saved._agent(), "mcpServers": servers}
    services = saved._services({"role": "READER"}, agent)
    services["graph_provider"].get_document = AsyncMock(return_value={"orgId": "org-1"})
    listing = AsyncMock(return_value=({"mcp-9": {"list_prs": "sha256:" + "d" * 64}}, frozenset({"mcp-9"})))
    with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
         patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock,
               return_value={"_key": "uk1", "email": "u1@x"}), \
         patch("app.api.routes.agent._enrich_agent_models", new_callable=AsyncMock), \
         patch("app.services.featureflag.platform_settings.is_actions_enabled", new_callable=AsyncMock,
               return_value=True), \
         patch("app.agents.mcp.service.is_mcp_enabled", new_callable=AsyncMock, return_value=True), \
         patch("app.harness.mcp_hub.settings.hub_enabled", return_value=hub), \
         patch("app.api.routes.agent._live_mcp_listing", listing):
        response = await get_agent_run_definition(saved._request(), "agent-1", first_use=first_use)
    return json.loads(response.body)["definition"], listing


async def _assistant(*, first_use: bool, hub: bool = True) -> tuple[dict[str, Any], AsyncMock]:
    from app.api.routes.agent import get_agent_run_definition

    services = assist._services()
    listing = AsyncMock(return_value=({"mcp-1": {"lookup_note": "sha256:" + "c" * 64}}, frozenset({"mcp-1"})))
    with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
         patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"_key": "uk1"}), \
         patch("app.api.routes.agent.get_assistant_agent", AsyncMock(return_value=(dict(assist._ASSISTANT), {}))), \
         patch("app.api.routes.agent.resolve_web_search", new_callable=AsyncMock, return_value=None), \
         patch("app.services.featureflag.platform_settings.is_actions_enabled", new_callable=AsyncMock,
               return_value=True), \
         patch("app.agents.mcp.service.is_mcp_enabled", new_callable=AsyncMock, return_value=True), \
         patch("app.harness.mcp_hub.settings.hub_enabled", return_value=hub), \
         patch("app.harness.assembly.descriptor_pins.ToolDescriptors",
               return_value=assist._Approvals({"mcp-1": {"lookup_note": "sha256:" + "b" * 64}})), \
         patch("app.api.routes.agent._live_mcp_listing", listing):
        response = await get_agent_run_definition(
            assist._request(assist._SESSION), ASSISTANT_AGENT_KEY, first_use=first_use
        )
    return json.loads(response.body)["definition"], listing


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la1_a_saved_agents_servers_are_granted_their_attached_tools_unlisted() -> None:
    definition, listing = await _saved(first_use=True)
    listing.assert_not_awaited()
    [server] = definition["mcpServers"]
    assert [t["name"] for t in server["tools"]] == ["list_prs"]
    assert "descriptorDigest" not in server["tools"][0], "pinned at the run's first use, not here"
    assert "atFirstUse" not in server


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la2_an_older_worker_still_gets_the_listing_and_its_pins() -> None:
    definition, listing = await _saved(first_use=False)
    listing.assert_awaited_once()
    assert definition["mcpServers"][0]["tools"][0]["descriptorDigest"] == "sha256:" + "d" * 64


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la3_the_default_chats_servers_are_granted_whole_and_nothing_is_listed() -> None:
    definition, listing = await _assistant(first_use=True)
    listing.assert_not_awaited()
    [server] = definition["mcpServers"]
    assert server["atFirstUse"] is True
    assert server["tools"] == [] and "unavailable" not in server


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la5_the_default_chat_for_an_older_worker_is_named_by_its_listing() -> None:
    definition, listing = await _assistant(first_use=False)
    listing.assert_awaited_once()
    [server] = definition["mcpServers"]
    assert "atFirstUse" not in server and [t["name"] for t in server["tools"]] == ["lookup_note"]


# ---- a turn that picks MCP tools (``mcpNames``) ----


async def _picked(
    *, stored: dict[str, list[str]], live: dict[str, dict[str, str]] | None = None,
    failures: tuple[dict[str, Any], ...] = (), servers: list[dict[str, Any]] | None = None, picks: str = "true",
    offers: list[str] | dict[str, list[str]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """The default chat's definition for a turn that picks MCP tools, and the servers that were listed. With ``offers``
    the real listing runs, and only the server's own answer is a stand-in."""
    from app.agents.agent_loop.mcp_tool_loader import MCPToolProvider
    from app.agents.mcp.models import MCPToolInfo
    from app.agents.mcp.naming import build_namespaced_tool_name
    from app.api.routes.agent import get_agent_run_definition

    attached = servers or list(assist._ASSISTANT["mcpServers"])
    asked: list[str] = []

    async def live_listing(_self: object, context: Any) -> tuple[dict[str, dict[str, str]], frozenset[str]]:  # noqa: ANN401
        asked.extend(s["instanceId"] for s in context.mcp_servers)
        context.mcp_tool_load_failures.extend(failures)
        return dict(live or {}), frozenset(live or {})

    async def answer(_self: object, server: Any, namespace: str) -> tuple[list[MCPToolInfo], None]:  # noqa: ANN401
        asked.append(server.instance_id)
        return [
            MCPToolInfo(name=name, namespaced_name=build_namespaced_tool_name(namespace, name), description=name, input_schema={})
            for name in (offers.get(server.instance_id, []) if isinstance(offers, dict) else offers or [])
        ], None

    configs = {s["instanceId"]: {"instance": {"_id": s["instanceId"]}, "auth": {}} for s in attached}
    with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=assist._services()), \
         patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"_key": "uk1"}), \
         patch("app.api.routes.agent.get_assistant_agent",
               AsyncMock(return_value=({**assist._ASSISTANT, "mcpServers": attached}, {}))), \
         patch("app.api.routes.agent.resolve_web_search", new_callable=AsyncMock, return_value=None), \
         patch("app.services.featureflag.platform_settings.is_actions_enabled", new_callable=AsyncMock,
               return_value=True), \
         patch("app.agents.mcp.service.is_mcp_enabled", new_callable=AsyncMock, return_value=True), \
         patch("app.api.routes.agent._resolve_mcp_server_configs",
               AsyncMock(side_effect=lambda _config, asked, **_: (configs, asked, [], []))), \
         patch("app.agents.agent_loop.mcp_known.stored_tool_names", AsyncMock(return_value=stored)), \
         patch("app.agents.agent_loop.mcp_session.MCPSessionManager.tools", answer), \
         patch.object(MCPToolProvider, "live_listing", live_listing if offers is None else MCPToolProvider.live_listing):
        response = await get_agent_run_definition(
            assist._request(assist._SESSION), ASSISTANT_AGENT_KEY, first_use=True, mcp_names=picks
        )
    return json.loads(response.body)["definition"]["mcpServers"], asked


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la6_a_pick_is_named_from_the_stored_catalog_and_nothing_is_listed() -> None:
    from app.agents.mcp.service import mcp_tool_full_name

    [attached] = assist._ASSISTANT["mcpServers"]
    [server], asked = await _picked(stored={"mcp-1": ["lookup_note", "write_note"]})
    assert asked == []
    assert server["atFirstUse"] is True
    assert [(t["name"], t["fullName"]) for t in server["tools"]] == [
        (name, mcp_tool_full_name(attached, name)) for name in ("lookup_note", "write_note")
    ]
    assert all(t.get("descriptorDigest") is None for t in server["tools"]), "pinned at the run's first use, not here"


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la7_only_a_server_with_nothing_stored_is_listed_for_a_pick() -> None:
    [first] = assist._ASSISTANT["mcpServers"]
    second = {**first, "instanceId": "mcp-2", "name": "Docs", "namespace": "docs"}
    servers, asked = await _picked(
        stored={"mcp-1": ["lookup_note"]}, live={"mcp-2": {"find": "sha256:" + "a" * 64}}, servers=[first, second],
    )
    assert asked == ["mcp-2"]
    assert {s["instanceId"]: [t["name"] for t in s["tools"]] for s in servers} == {
        "mcp-1": ["lookup_note"], "mcp-2": ["find"],
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la8_a_server_a_pick_cannot_be_named_on_is_not_granted_whole_and_says_why() -> None:
    [server], _ = await _picked(stored={}, failures=({"instanceId": "mcp-1", "reason": "unauthorized"},))
    assert server["tools"] == [] and "atFirstUse" not in server
    assert server["unavailable"]["reason"] == "sign_in"


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la9_a_server_no_pick_is_named_after_is_not_listed_and_nothing_is_said_of_it() -> None:
    [first] = assist._ASSISTANT["mcpServers"]
    notes = {**first, "typeId": None, "name": "Notes", "namespace": "notes"}
    docs = {**notes, "instanceId": "mcp-2", "name": "Docs", "namespace": "docs"}
    servers, asked = await _picked(
        stored={}, live={"mcp-1": {"find": "sha256:" + "a" * 64}}, servers=[notes, docs], picks="mcp_notes_find",
    )
    assert asked == ["mcp-1"], "a server that does not answer must not hold up a turn that did not pick it"
    assert [t["fullName"] for t in servers[0]["tools"]] == ["mcp_notes_find"]
    assert servers[1]["tools"] == [] and servers[1]["atFirstUse"] is True
    assert servers[1].get("unavailable") is None
    _, asked = await _picked(stored={}, servers=[notes, docs], picks="mcp_gone_find")
    assert asked == [], "a pick of no server here asks none"


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la10_every_server_a_pick_may_be_named_after_is_listed() -> None:
    [first] = assist._ASSISTANT["mcpServers"]
    names = {"mcp-1": "a", "mcp-2": "a_b", "mcp-3": "a_b_77ab", "mcp-4": "b"}
    servers = [{**first, "instanceId": key, "name": name, "namespace": name} for key, name in names.items()]
    _, asked = await _picked(stored={}, servers=servers, picks="jira.search,mcp_a_b_find")
    assert asked == ["mcp-1", "mcp-2"], "both may have it, and then the pick names neither"
    _, asked = await _picked(stored={}, servers=servers, picks="mcp_a_b_77ab_find")
    assert asked == ["mcp-1", "mcp-2", "mcp-3"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la12_a_server_that_could_not_name_its_tools_says_how_their_names_start() -> None:
    [first] = assist._ASSISTANT["mcpServers"]
    names = {"mcp-1": "a", "mcp-2": "a B/c"}
    attached = [{**first, "instanceId": key, "name": name, "namespace": name} for key, name in names.items()]
    named, silent = (await _picked(
        stored={"mcp-1": ["b_c_find"]}, failures=({"instanceId": "mcp-2", "reason": "timeout"},), servers=attached,
        picks="mcp_a_b_c_find",
    ))[0]
    assert [t["fullName"] for t in named["tools"]] == ["mcp_a_b_c_find"] and "namespace" not in named
    assert silent["unavailable"]["reason"] == "unreachable" and silent["namespace"] == "a_b_c"


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
@pytest.mark.parametrize("attached_tools", [None, [{"name": "lookup_note"}]])
async def test_la13_the_real_listing_names_a_picked_server(attached_tools: list[dict[str, Any]] | None) -> None:
    [first] = assist._ASSISTANT["mcpServers"]
    attached = {**first, "namespace": "notes", **({} if attached_tools is None else {"tools": attached_tools})}
    [server], asked = await _picked(
        stored={}, servers=[attached], picks="mcp_notes_lookup_note", offers=["lookup_note"],
    )
    assert asked == ["mcp-1"]
    assert [t["fullName"] for t in server["tools"]] == ["mcp_notes_lookup_note"] and server["atFirstUse"] is True
    assert server.get("unavailable") is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
@pytest.mark.parametrize("first", ["mcp-1", "mcp-2"])
async def test_la14_two_servers_with_a_tool_of_one_full_name_both_name_it(first: str) -> None:
    [server] = assist._ASSISTANT["mcpServers"]
    attached = [
        {**server, "instanceId": key, "name": name, "namespace": name}
        for key, name in {"mcp-1": "a", "mcp-2": "a_b"}.items()
    ]
    named, _ = await _picked(
        stored={}, servers=sorted(attached, key=lambda s: s["instanceId"] != first), picks="mcp_a_b_find",
        offers={"mcp-1": ["b_find", "x"], "mcp-2": ["find", "read"]},
    )
    assert {s["instanceId"]: {t["fullName"] for t in s["tools"]} for s in named} == {
        "mcp-1": {"mcp_a_b_find", "mcp_a_x"}, "mcp-2": {"mcp_a_b_find", "mcp_a_b_read"},
    }


def test_la15_a_server_that_holds_a_tool_back_says_how_its_names_start() -> None:
    from app.agents.run_definition import build_run_definition

    server = {"instanceId": "mcp-2", "name": "Two", "typeId": "github", "namespace": "github_ab12", "atFirstUse": True,
              "tools": [{"name": "x", "fullName": "mcp_github_ab12_x"}]}
    for held in (["find"], []):
        definition = build_run_definition(
            {"mcpServers": [{**server, "held": held}]}, agent_key=ASSISTANT_AGENT_KEY, actions_enabled=True,
            mcp_enabled=True, web_search_provider=None,
        )
        [sent] = definition.model_dump(by_alias=True, mode="json")["mcpServers"]
        assert sent.get("namespace") == ("github_ab12" if held else None)


@pytest.mark.parametrize("namespace", ["notes", "Team Docs", "my-host/v2", "x" * 24, "customer relations tracker 2", "k" * 60, "é"])
@pytest.mark.parametrize("tool", ["find", "a.b/c", "t" * 80])
def test_la11_a_tools_full_name_is_always_named_after_its_server(namespace: str, tool: str) -> None:
    from app.agents.mcp.naming import build_namespaced_tool_name, may_name_tool_of

    assert may_name_tool_of(build_namespaced_tool_name(namespace, tool), namespace)
    assert not may_name_tool_of(build_namespaced_tool_name("other", tool), namespace)


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
@pytest.mark.parametrize("first_use", [False, True], ids=["older-worker", "first-use"])
async def test_la16_a_server_the_agent_may_not_use_is_neither_granted_nor_listed(
    *, first_use: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    unusable = AsyncMock(return_value=frozenset({"mcp-9"}))
    monkeypatch.setattr("app.edition_config.unusable_agent_mcp_server_ids", unusable)
    definition, listing = await _saved(first_use=first_use)
    assert definition["mcpServers"] == []
    listing.assert_not_awaited()
    assert unusable.await_args is not None and unusable.await_args.kwargs["agent"]["_key"] == "agent-1"


_EVERY = {"instanceId": "mcp-all", "name": "github", "typeId": "github", "allTools": True}
_CHOSEN = {
    "instanceId": "mcp-9", "name": "jira", "typeId": "jira", "allTools": False,
    "tools": [{"name": "list_prs", "fullName": "mcp_jira_list_prs"}],
}


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
@pytest.mark.parametrize("listed", [[], [{"name": "old", "fullName": "mcp_github_old"}]], ids=["no-list", "saved-list"])
async def test_la17_a_server_attached_with_all_its_tools_is_granted_whole(listed: list[dict[str, str]]) -> None:
    definition, listing = await _saved(first_use=True, servers=[_CHOSEN, {**_EVERY, "tools": listed}])
    listing.assert_not_awaited()
    chosen, every = definition["mcpServers"]
    assert "atFirstUse" not in chosen and [t["name"] for t in chosen["tools"]] == ["list_prs"]
    assert every["atFirstUse"] is True
    assert [t["name"] for t in every["tools"]] == [t["name"] for t in listed], "what a turn may choose from by name"


@pytest.mark.asyncio
async def test_la18_under_an_approval_gate_all_tools_are_the_approved_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.harness.mcp_hub import run_pinning

    class Gate(run_pinning.LiveMcpPinning):
        async def assistant_servers(self, servers, base, *, first_use, list_servers):  # noqa: ANN202
            return [{**s, "tools": [{"name": "approved", "fullName": "mcp_github_approved"}]} for s in servers], base

    monkeypatch.setattr(run_pinning, "mcp_run_pinning", AsyncMock(return_value=Gate()))
    definition, _ = await _saved(first_use=True, servers=[{**_EVERY, "tools": [{"name": "old", "fullName": "x_old"}]}])
    [server] = definition["mcpServers"]
    assert "atFirstUse" not in server and [t["name"] for t in server["tools"]] == ["approved"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_approvals_open")
async def test_la19_a_server_the_agent_may_not_use_is_not_granted_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.edition_config.unusable_agent_mcp_server_ids", AsyncMock(return_value=frozenset({"mcp-all"})),
    )
    definition, listing = await _saved(first_use=True, servers=[_CHOSEN, _EVERY])
    assert [server["instanceId"] for server in definition["mcpServers"]] == ["mcp-9"]
    listing.assert_not_awaited()
