"""Two connections of one app where a run loads one (``INSTANCE_TOOL_IDS`` off, the default).

The real run definition projection, tool loader and catalog run; only the stores and the client factory are faked.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.agents.agent_loop.instance_creator import one_toolset_per_app
from app.agents.run_definition import build_run_definition, signed_in_first
from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.two_connections import two_connections_refusal
from harness_core.driver.refusal import RunRefused
from harness_core.effects.types import default_lifted, refresh_policy
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable.capability import TWO_CONNECTIONS
from harness_core.logs import HarnessLog
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.support.config_service import FakeConfigurationService

from . import world as w
from .test_instance_tool_ids import (
    A_CREATE,
    A_SEARCH,
    B_CREATE,
    B_SEARCH,
    SECOND,
    TWO,
    _build,
    _jira,
    _services,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

ONE_NAMED = "jira__search_issues"


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("INSTANCE_TOOL_IDS", raising=False)
    with w.deployment():
        yield


def _definition(toolsets: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    built = build_run_definition(
        {"toolsets": toolsets}, agent_key="agentIdPlaceholder", actions_enabled=True, mcp_enabled=False,
        web_search_provider=None,
    )
    return [(t.name, t.instance_id) for t in built.toolsets]


def test_the_run_is_offered_only_the_connection_it_will_load() -> None:
    assert _definition(TWO) == [("jira", w.JIRA)]
    assert _definition([TWO[1], TWO[0]]) == [("jira", SECOND)]


def test_connections_of_different_apps_are_all_offered() -> None:
    slack = {"name": "slack", "instanceId": "s1"}
    assert _definition([slack, *TWO]) == [("slack", "s1"), ("jira", w.JIRA)]


def test_one_app_under_a_short_and_a_long_name_is_one_app() -> None:
    long, short = {"name": "Google Drive", "instanceId": "d1"}, {"name": "drive", "instanceId": "d2"}
    assert _definition([long, short]) == [("Google Drive", "d1")]


def test_with_instance_tool_ids_both_are_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INSTANCE_TOOL_IDS", "true")
    assert _definition(TWO) == [("jira", w.JIRA), ("jira", SECOND)]


async def test_a_run_pinned_to_both_ends_at_once_with_a_sentence() -> None:
    with pytest.raises(RunRefused) as refused:
        await _build(_services(TWO), [A_SEARCH, B_SEARCH])
    assert refused.value.error_type == TWO_CONNECTIONS
    assert str(refused.value) == (
        "This task was set up with two Jira connections, which can't be used together, so nothing was done. "
        "Send your message again."
    )


async def test_a_run_pinned_to_one_of_two_builds_and_its_tools_name_the_connection() -> None:
    runtime = await _build(_services(TWO), [A_SEARCH])
    assert runtime.tools.describe(ONE_NAMED).tool_id == A_SEARCH  # type: ignore[union-attr]
    schema = next(s for s in runtime.tools.schemas() or [] if s.name == ONE_NAMED)  # type: ignore[union-attr]
    assert "Acme Jira" in schema.description


async def test_a_connection_named_like_its_app_adds_nothing_to_the_tools() -> None:
    runtime = await _build(_services([_jira(w.JIRA, "Jira")]), [A_SEARCH])
    schema = next(s for s in runtime.tools.schemas() or [] if s.name == ONE_NAMED)  # type: ignore[union-attr]
    assert not schema.description.startswith("[")


def _listed(services: w.Services, *instances: str) -> w.Services:
    services.config.put("/services/toolset-instances", [{"_id": i, "orgId": w.ORG, "toolsetType": "jira"} for i in instances])
    return services


async def _write_rule(*instances: str) -> tuple[str, bool, bool]:
    services = _listed(_services([TWO[0]]), *instances)
    runtime = await w.first_use(await _build(services, [A_SEARCH, A_CREATE]))
    await refresh_policy(runtime.approval)
    call = ToolCall(id="c", name="jira__create_issue", arguments={"title": "t"})
    effect = runtime.tools.describe("jira__create_issue")  # type: ignore[union-attr]
    assert effect is not None
    policy = runtime.approval
    return policy(call, effect), policy.grant_answers(call, effect), default_lifted(policy, call, effect)  # type: ignore[attr-defined]


async def test_a_durable_write_runs_unasked_on_the_only_connection() -> None:
    assert (await _write_rule(w.JIRA))[0] == "allow"


async def test_a_durable_write_asks_beside_another_signed_in_connection() -> None:
    decision, granted, lifted = await _write_rule(w.JIRA, SECOND)
    # Neither "allow for this conversation" nor an Allow saved for the tool answers which connection.
    assert (decision, granted, lifted) == ("ask", False, False)


async def test_a_durable_card_names_the_connection_the_write_goes_to() -> None:
    services = _listed(_services([TWO[0]]), w.JIRA, SECOND)
    runtime = await w.first_use(await _build(services, [A_CREATE]))
    await refresh_policy(runtime.approval)
    call = ToolCall(id="c", name="jira__create_issue", arguments={"title": "t"})
    effect = runtime.tools.describe("jira__create_issue")  # type: ignore[union-attr]
    assert effect is not None
    reason = runtime.approval.ask_reason(call, effect)  # type: ignore[attr-defined]
    assert reason is not None
    assert "Acme Jira" in reason["destination"]["label"]  # type: ignore[index]
    assert reason["conversationGrant"] is False


def test_a_saved_agents_github_connection_beside_the_repositorys_says_what_to_change() -> None:
    own = {"name": "github", "instanceId": "gh-own", "displayName": "GitHub"}
    repository = {"name": "github", "instanceId": "gh-repo", "displayName": "GitHub"}
    refused = two_connections_refusal([own, repository], "gh-repo")
    assert refused is not None and "Choose the agent's connection for the repository" in str(refused)
    assert "Send your message again" not in str(refused)


def test_one_connection_listed_twice_keeps_the_tools_of_both_entries() -> None:
    first = {**TWO[0], "tools": [{"name": "search_issues", "fullName": "jira.search_issues"}]}
    again = {**TWO[0], "tools": [{"name": "create_issue", "fullName": "jira.create_issue"}]}
    assert one_toolset_per_app([first, again, TWO[1]]) == [first, again]
    assert two_connections_refusal([first, again], None) is None
    assert _definition([first, again]) == [("jira", w.JIRA), ("jira", w.JIRA)]


@pytest.mark.parametrize(("signed_in", "named"), [((SECOND,), SECOND), ((w.JIRA, SECOND), w.JIRA), ((), w.JIRA)])
async def test_the_definition_names_the_connection_the_person_is_signed_in_to(
    signed_in: tuple[str, ...], named: str,
) -> None:
    config = FakeConfigurationService()
    for instance in signed_in:
        config.put(f"/services/toolsets/{instance}/{w.ACTOR}", {"isAuthenticated": True})
    listed = await signed_in_first(list(TWO), config, w.ACTOR)
    assert {instance for _, instance in _definition(listed)} == {named}  # type: ignore[arg-type]


class _ScheduleRoute:
    """Node as a fired run's attempt reaches it: the connections of the schedule behind the run."""

    def __init__(self, held: dict[str, str]) -> None:
        self.held = held
        self.asked: list[str] = []

    def log(self, name: str) -> HarnessLog:
        return HarnessLog.named(name)

    async def get(self, suffix: str, *, params: dict[str, Any], operation: str) -> httpx.Response:
        self.asked.append(suffix)
        return httpx.Response(
            200, json={"scheduled": True, "connections": self.held}, request=httpx.Request("GET", "http://node/x"),
        )


@pytest.mark.parametrize(
    ("held", "signed_in", "decision"),
    [
        ({}, (w.JIRA,), "ask"),
        ({"jira": w.JIRA}, (w.JIRA, SECOND), "allow"),
        ({"jira": SECOND}, (w.JIRA,), "deny"),
    ],
)
async def test_a_fired_runs_write_compares_with_its_schedules_connection(
    held: dict[str, str], signed_in: tuple[str, ...], decision: str,
) -> None:
    route = _ScheduleRoute(held)
    services = _listed(_services([TWO[0]]), *signed_in)
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    assembler = PipesHubRuntimeAssembler(services, model_factory=w.model_factory(port))
    fired = w.claim(
        w.pinned_spec(tool_ids=[A_SEARCH, A_CREATE]),
        trigger={"kind": "cron", "scheduleId": "sch-1", "firingId": "f-1", "slotAt": "2026-01-01T00:00:00Z"},
    )
    runtime = await w.first_use(await assembler.build(dataclasses.replace(fired, attempt_route=route)))  # type: ignore[arg-type]
    await refresh_policy(runtime.approval)
    call = ToolCall(id="c", name="jira__create_issue", arguments={"title": "t"})
    effect = runtime.tools.describe("jira__create_issue")  # type: ignore[union-attr]
    assert effect is not None
    assert runtime.approval(call, effect) == decision
    assert route.asked == ["/schedule-connections"]


@pytest.mark.parametrize("fired", [True, False], ids=["fired", "chat"])
async def test_a_run_pinned_to_the_second_listed_connection_loads_that_one(fired: bool) -> None:
    services = _listed(_services(TWO), w.JIRA, SECOND)
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    trigger = {"kind": "cron", "scheduleId": "sch-1", "firingId": "f-1", "slotAt": "2026-01-01T00:00:00Z"}
    claim = w.claim(w.pinned_spec(tool_ids=[B_SEARCH, B_CREATE]), **({"trigger": trigger} if fired else {}))
    if fired:
        claim = dataclasses.replace(claim, attempt_route=_ScheduleRoute({"jira": SECOND}))
    assembler = PipesHubRuntimeAssembler(services, model_factory=w.model_factory(port))
    runtime = await w.first_use(await assembler.build(claim))  # type: ignore[arg-type]
    await refresh_policy(runtime.approval)
    effect = runtime.tools.describe("jira__create_issue")  # type: ignore[union-attr]
    assert effect is not None and effect.tool_id == B_CREATE
    call = ToolCall(id="c", name="jira__create_issue", arguments={"title": "t"})
    assert runtime.approval(call, effect) == ("allow" if fired else "ask")
