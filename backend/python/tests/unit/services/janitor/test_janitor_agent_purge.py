"""Agents and templates removed for good: what goes with them, the order of the stores, and the windows."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.agents import agent_purge
from app.agents.agent_purge import (
    OrgResolver,
    plan_agent_purge,
    purge_agent,
    purge_template,
)
from app.config.constants.arangodb import CollectionNames as C
from app.services.janitor.tasks import agent_purge as task_module
from app.services.janitor.tasks.agent_purge import AgentPurgeTask
from tests.unit.services.janitor.support import DAY, NOW, FakeGraph, make_ctx

AGENTS = C.AGENT_INSTANCES.value
TOOLSETS = C.AGENT_TOOLSETS.value
KNOWLEDGE = C.AGENT_KNOWLEDGE.value
TOOLS = C.AGENT_TOOLS.value
VERSIONS = C.AGENT_VERSIONS.value


@pytest.fixture
def graph() -> FakeGraph:
    return FakeGraph()


def _agent(graph: FakeGraph, key: str, *, deleted_ago: int | None = 40 * DAY, org: str | None = "org-a", **extra: object) -> None:
    fields: dict[str, Any] = {"createdBy": "u1", **extra}
    if org:
        fields["orgId"] = org
    if deleted_ago is not None:
        fields.update(isDeleted=True, deletedAtTimestamp=NOW - deleted_ago)
    graph.put(AGENTS, key, **fields)


def _with_toolset(graph: FakeGraph, agent: str, toolset: str, tool: str) -> None:
    graph.put(TOOLSETS, toolset)
    graph.put(TOOLS, tool)
    graph.link(C.AGENT_HAS_TOOLSET.value, f"{AGENTS}/{agent}", f"{TOOLSETS}/{toolset}")
    graph.link(C.TOOLSET_HAS_TOOL.value, f"{TOOLSETS}/{toolset}", f"{TOOLS}/{tool}")


# --- the library ---------------------------------------------------------------------------------------------------


async def test_plan_takes_only_what_no_other_agent_holds(graph: FakeGraph) -> None:
    _agent(graph, "a1")
    _agent(graph, "a2", deleted_ago=None)
    _with_toolset(graph, "a1", "ts-own", "tool-own")
    graph.put(KNOWLEDGE, "kn-shared")
    graph.link(C.AGENT_HAS_KNOWLEDGE.value, f"{AGENTS}/a1", f"{KNOWLEDGE}/kn-shared")
    graph.link(C.AGENT_HAS_KNOWLEDGE.value, f"{AGENTS}/a2", f"{KNOWLEDGE}/kn-shared")

    plan = await plan_agent_purge(graph, "a1")

    assert plan.children[TOOLSETS] == ["ts-own"]
    assert plan.children[KNOWLEDGE] == []
    assert plan.tools == ["tool-own"]


async def test_a_tool_another_toolset_keeps_stays(graph: FakeGraph) -> None:
    _agent(graph, "a1")
    _agent(graph, "a2", deleted_ago=None)
    _with_toolset(graph, "a1", "ts-1", "tool-shared")
    graph.put(TOOLSETS, "ts-2")
    graph.link(C.AGENT_HAS_TOOLSET.value, f"{AGENTS}/a2", f"{TOOLSETS}/ts-2")
    graph.link(C.TOOLSET_HAS_TOOL.value, f"{TOOLSETS}/ts-2", f"{TOOLS}/tool-shared")

    plan = await plan_agent_purge(graph, "a1")

    assert plan.children[TOOLSETS] == ["ts-1"]
    assert plan.tools == []


async def test_purge_removes_the_agent_its_children_and_versions(graph: FakeGraph) -> None:
    _agent(graph, "a1")
    _with_toolset(graph, "a1", "ts-1", "tool-1")
    graph.put(VERSIONS, "a1_v1", orgId="org-a", agentKey="a1")
    graph.put(VERSIONS, "other_v1", orgId="org-a", agentKey="other")

    removed = await purge_agent(graph, "org-a", "a1")

    assert removed is not None and removed[AGENTS] == 1 and removed[VERSIONS] == 1
    assert not graph.has(AGENTS, "a1") and not graph.has(TOOLSETS, "ts-1") and not graph.has(TOOLS, "tool-1")
    assert graph.has(VERSIONS, "other_v1")
    assert graph.edges == []


async def test_a_live_agent_is_never_purged(graph: FakeGraph) -> None:
    _agent(graph, "a1", deleted_ago=None)
    _with_toolset(graph, "a1", "ts-1", "tool-1")

    assert await purge_agent(graph, "org-a", "a1") is None
    assert graph.has(AGENTS, "a1") and graph.has(TOOLSETS, "ts-1")


async def test_purge_template_needs_the_delete_flag(graph: FakeGraph) -> None:
    graph.put(C.AGENT_TEMPLATES.value, "t-live")
    graph.put(C.AGENT_TEMPLATES.value, "t-gone", isDeleted=True)

    assert await purge_template(graph, "t-live") is False
    assert await purge_template(graph, "t-gone") is True
    assert graph.has(C.AGENT_TEMPLATES.value, "t-live") and not graph.has(C.AGENT_TEMPLATES.value, "t-gone")


async def test_resolver_falls_back_to_the_creator_org(graph: FakeGraph) -> None:
    graph.put(C.USERS.value, "u1", orgId="org-b")
    resolver = OrgResolver(graph)

    assert await resolver.org_of({"orgId": "org-a", "createdBy": "u1"}) == "org-a"
    assert await resolver.org_of({"createdBy": "u1"}) == "org-b"
    assert await resolver.org_of({"createdBy": "missing"}) is None
    assert await resolver.org_of({}) is None


async def test_resolver_without_a_creator_takes_a_grantee_org_then_the_only_org(graph: FakeGraph) -> None:
    graph.put(C.TEAMS.value, "t1", orgId="org-c")
    graph.link(C.PERMISSION.value, f"{C.TEAMS.value}/t1", f"{AGENTS}/shared")
    graph.link(C.PERMISSION.value, f"{C.ORGS.value}/org-d", f"{C.AGENT_TEMPLATES.value}/tpl")
    resolver = OrgResolver(graph, ["org-a", "org-b"])

    assert await resolver.org_of({"_key": "shared", "createdBy": "gone"}) == "org-c"
    assert await resolver.org_of({"_key": "tpl"}, C.AGENT_TEMPLATES.value) == "org-d"
    assert await resolver.org_of({"_key": "alone", "createdBy": "gone"}) is None
    assert await OrgResolver(graph, ["org-a"]).org_of({"_key": "alone", "createdBy": "gone"}) == "org-a"


async def test_delete_agent_chats_posts_with_an_org_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.janitor.node_call.nodejs_endpoint", AsyncMock(return_value="http://node"))
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "s"}
    transport = AsyncMock()
    transport.post.return_value = (200, {"deleted": 2})

    assert await agent_purge.delete_agent_chats(config, "org-a", "a/1", transport) is True
    url = transport.post.await_args.args[0]
    assert url == "http://node/api/v1/agents/a%2F1/conversations/internal/soft-delete"
    assert transport.post.await_args.kwargs["headers"]["Authorization"].startswith("Bearer ")

    transport.post.return_value = (500, None)
    assert await agent_purge.delete_agent_chats(config, "org-a", "a1", transport) is False
    config.get_config.return_value = {}
    assert await agent_purge.delete_agent_chats(config, "org-a", "a1", transport) is False


# --- the task ------------------------------------------------------------------------------------------------------


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def revoke(config, org, key, logger) -> dict:
        calls.append(f"revoke:{org}:{key}")
        return {"toolsetCredentials": 0, "mcpCredentials": 0, "apiToolsetCredentials": 0}

    async def chats(config, org, key, transport) -> bool:
        calls.append(f"chats:{org}:{key}")
        return True

    monkeypatch.setattr(task_module, "revoke_agent_credentials", revoke)
    monkeypatch.setattr(task_module, "delete_agent_chats", chats)
    return calls


def _preexisting(**more: object) -> dict:
    return {"tasks": {"agentPurge": {"includePreexisting": True, **more}}}


async def test_revokes_then_deletes_chats_then_the_graph(graph: FakeGraph, steps: list[str]) -> None:
    _agent(graph, "a1")
    result = await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting()))

    assert steps == ["revoke:org-a:a1", "chats:org-a:a1"]
    assert result.deleted == 1 and not graph.has(AGENTS, "a1")


async def test_a_chat_failure_keeps_the_agent(graph: FakeGraph, steps: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_module, "delete_agent_chats", AsyncMock(return_value=False))
    _agent(graph, "a1")
    ctx = make_ctx(graph, raw=_preexisting())

    result = await AgentPurgeTask().run_batch(ctx)

    assert result.failed == 1 and graph.has(AGENTS, "a1")
    assert "agentInstances/a1" in ctx.attempts._entries


async def test_a_failed_revoke_keeps_the_agent(graph: FakeGraph, steps: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        task_module, "revoke_agent_credentials",
        AsyncMock(return_value={"toolsetCredentials": None, "mcpCredentials": 0, "apiToolsetCredentials": 0}),
    )
    _agent(graph, "a1")

    result = await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting()))

    assert result.failed == 1 and graph.has(AGENTS, "a1")


async def test_within_grace_or_before_the_marker_is_kept(graph: FakeGraph, steps: list[str]) -> None:
    _agent(graph, "recent", deleted_ago=DAY)
    _agent(graph, "old", deleted_ago=40 * DAY)

    result = await AgentPurgeTask().run_batch(make_ctx(graph))

    assert result.deleted == 0 and graph.has(AGENTS, "old") and graph.has(AGENTS, "recent")
    assert result.cursor is not None and result.cursor["since"] == NOW


async def test_the_grace_override_shortens_the_window(graph: FakeGraph, steps: list[str]) -> None:
    _agent(graph, "a1", deleted_ago=120_000)

    ctx = make_ctx(graph, raw=_preexisting(), env={"AGENT_PURGE_GRACE_SECONDS": "60"})
    result = await AgentPurgeTask().run_batch(ctx)

    assert result.deleted == 1 and not graph.has(AGENTS, "a1")


async def test_dry_run_calls_nothing(graph: FakeGraph, steps: list[str]) -> None:
    _agent(graph, "a1")

    result = await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting(), dry_run=True))

    assert result.deleted == 1 and steps == [] and graph.has(AGENTS, "a1")


async def test_another_orgs_agent_waits_for_its_own_pass(graph: FakeGraph, steps: list[str]) -> None:
    graph.orgs = ["org-a", "org-b"]
    _agent(graph, "b1", org="org-b")

    first = await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting()))
    assert first.deleted == 0 and graph.has(AGENTS, "b1") and first.more

    cursor = first.cursor
    while cursor and cursor.get("org") != "org-b":
        cursor = (await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting(), cursor=cursor))).cursor
    await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting(), cursor=cursor))
    assert steps == ["revoke:org-b:b1", "chats:org-b:b1"] and not graph.has(AGENTS, "b1")


async def test_an_agent_with_no_org_and_no_creator_is_left_when_several_orgs_could_own_it(
    graph: FakeGraph, steps: list[str],
) -> None:
    graph.orgs = ["org-a", "org-b"]
    _agent(graph, "a1", org=None, createdBy="")

    result = await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting()))

    assert result.processed == 0 and graph.has(AGENTS, "a1")


async def test_an_agent_with_no_org_whose_creator_is_gone_is_purged_on_a_one_org_install(
    graph: FakeGraph, steps: list[str],
) -> None:
    _agent(graph, "a1", org=None, createdBy="gone")

    result = await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting()))

    assert result.deleted == 1 and not graph.has(AGENTS, "a1")


async def test_deleted_templates_are_purged(graph: FakeGraph, steps: list[str]) -> None:
    graph.put(C.AGENT_TEMPLATES.value, "t1", orgId="org-a", isDeleted=True, deletedAtTimestamp=NOW - 40 * DAY)

    cursor = {"org": "org-a", "phase": C.AGENT_TEMPLATES.value, "since": NOW}
    result = await AgentPurgeTask().run_batch(make_ctx(graph, raw=_preexisting(), cursor=cursor))

    assert result.deleted == 1 and not graph.has(C.AGENT_TEMPLATES.value, "t1")


def test_ships_dry_run() -> None:
    task = AgentPurgeTask()
    assert (task.default_enabled, task.default_dry_run) == (True, True)
