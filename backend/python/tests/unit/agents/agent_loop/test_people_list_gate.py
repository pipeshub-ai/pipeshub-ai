"""A tool that lists people runs on a shared credential only when an admin chose it and confirmed the agent.

A service account agent's tools run with the agent's stored credential for everyone who uses it, so a tool
declared ``people=enumerate`` (users, members, groups, sharees, roles or access requests) would show each of
them what the credential's account sees. On such a run it is offered only when the agent's tool list names it
and an org admin has confirmed the agent (``app/agents/agent_tool_confirmation.py``); a ``people=resolve`` tool
is always offered. A run for a person on an ordinary agent is unchanged: every picked tool, with the asker's
own token.

Both tool assemblies are driven: the durable worker's (``build_tool_environment``, then the loader its tool
source runs) and the chat route's (its ``query_info`` through ``build_initial_state`` into the loader). The
client factory records the credential each toolset was built with.
"""

from __future__ import annotations

import copy
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from app.agent_loop_lib.tools.base import Tag
from app.agent_loop_lib.tools.decorators import tool
from app.agents.agent_loop.compact_prompt import CompactPromptBuilder
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.tool_loader import PipesHubToolLoader, confirmation_note
from app.agents.tools.factories.registry import ClientFactoryRegistry
from app.harness.assembly.context import RunContext
from app.harness.assembly.tool_environment import (
    build_tool_environment,
    toolset_tool_id,
)
from app.modules.agents.qna.chat_state import build_initial_state
from harness_core.effects.failures import ToolFailure
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.support.log_capture import logged_line
from tests.unit.harness.assembly import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.support.config_service import FakeConfigurationService

AGENT_TOKEN = "agent-stored-token"
ASKER_TOKEN = "asker-own-token"
LIST_USERS = "jira__list_users"
SEARCH_USERS = "jira__search_users"
SEARCH_ISSUES = "jira__search_issues"
CREATOR = "ukey-creator"


class PeopleJira(w.FakeJira):
    """Jira with a tool of each people class."""

    @tool(
        path="/tools/jira/search_users",
        short_description="Find a user",
        description="Find a Jira user by name.",
        tags=[Tag("type", "read"), Tag("effect", "read"), Tag("people", "resolve")],
    )
    async def search_users(self) -> str:
        return "[]"

    @tool(
        path="/tools/jira/list_users",
        short_description="List users",
        description="List every Jira user.",
        tags=[Tag("type", "read"), Tag("effect", "read"), Tag("people", "enumerate")],
    )
    async def list_users(self) -> str:
        return "[]"


class _Catalog(w.ToolsetCatalog):
    def get_all_toolsets(self) -> dict[str, dict[str, Any]]:
        toolsets = super().get_all_toolsets()
        toolsets["jira"] = {**toolsets["jira"], "class": PeopleJira}
        return toolsets


class _RecordingFactory:
    def __init__(self) -> None:
        self.tokens: list[str] = []

    async def create_client(self, config_service: object, logger: object, config: dict, state: dict) -> dict:
        self.tokens.append(str((config.get("auth") or {}).get("token")))
        return {"config": config}


PICKED = ["search_issues", "search_users", "list_users"]


def _agent(*, service: bool, tools: list[str] | None = PICKED) -> dict[str, Any]:
    toolset: dict[str, Any] = {"name": "jira", "instanceId": w.JIRA, "displayName": "Jira"}
    toolset["tools"] = [{"name": n, "fullName": f"jira.{n}"} for n in tools or []]
    return w.agent_doc(
        isServiceAccount=service, createdBy=CREATOR, toolsets=[toolset], mcpServers=[], knowledge=[],
    )


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[_RecordingFactory]:
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")
    recording = _RecordingFactory()
    with w.deployment(), \
         patch("app.agents.registry.toolset_registry.get_toolset_registry", _Catalog), \
         patch.object(ClientFactoryRegistry, "_factories", {"jira": recording}):
        yield recording


def _config(
    *, confirmed: bool = False, confirmed_tools: list[str] = PICKED, confirmed_instance: str = w.JIRA,
    credential_version: str = "v-1", confirmed_version: str = "v-1", set_by_admin: bool = False,
) -> FakeConfigurationService:
    """The durable world's config, with each owner's stored Jira credential: the agent's, and the asker's own.
    ``confirmed_tools``: the Jira tools the agent selected when an admin confirmed it, on ``confirmed_instance``,
    whose credential was then ``confirmed_version``; the agent's credential is now ``credential_version``."""
    config = w.Services().config
    config.answer("/services/toolsets/", lambda key: {
        "isAuthenticated": True,
        "auth": {"token": AGENT_TOKEN if key.endswith(f"/{w.AGENT}") else ASKER_TOKEN},
        "credentialVersion": credential_version,
        "setByAdmin": set_by_admin,
    })
    if confirmed:
        config.put(f"/services/agent-tool-confirmations/{w.ORG}/{w.AGENT}", {
            "confirmedBy": "admin-1", "confirmedAt": 1, "tools": {"jira": sorted(confirmed_tools)},
            "instances": {"jira": [confirmed_instance]}, "credentials": {confirmed_instance: confirmed_version},
            "instanceTools": {confirmed_instance: sorted(confirmed_tools)},
        })
    return config


async def _harness_context(agent: dict[str, Any], config: FakeConfigurationService) -> AgentContext:
    """The durable worker's assembly: the run's environment, as its tool source then loads it."""
    services = w.Services(agent=agent)
    services.config = config
    services.graph.config_service = config
    world_document = services.graph.get_document.side_effect

    def document(key: str, collection: str, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
        # A service account agent's knowledge is read as its creator: a live account of the org.
        if collection == "users" and key == CREATOR:
            return {"_key": CREATOR, "userId": "u-creator", "orgId": w.ORG, "isActive": True}
        return world_document(key, collection, *args, **kwargs)

    services.graph.get_document.side_effect = document
    tool_ids = [toolset_tool_id(ts, t["name"]) for ts in agent["toolsets"] for t in ts["tools"]]
    run = RunContext.from_claim(w.claim(w.pinned_spec(tool_ids=tool_ids, kb=[]), chat_mode="quick"))
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    env = await build_tool_environment(run, services, await w.model_factory(port)(run, services))
    return env.context


async def _classic_context(agent: dict[str, Any], config: FakeConfigurationService) -> AgentContext:
    """The chat route's assembly: its query_info (``credentialOwner`` is the agent key on a service account
    agent, else the asker, as ``test_agent_acts_as_caller`` pins) through the state into the loader."""
    service = bool(agent.get("isServiceAccount"))
    owner = w.AGENT if service else w.ACTOR
    query_info = {
        "query": "who is on the team?",
        "toolsets": copy.deepcopy(agent["toolsets"]),
        "toolsetConfigs": {
            ts["instanceId"]: await config.get_config(f"/services/toolsets/{ts['instanceId']}/{owner}")
            for ts in agent["toolsets"]
        },
        "is_service_account": False,
        "service_agent": service,
        "credentialOwner": owner,
        "agentKey": w.AGENT,
    }
    state = build_initial_state(
        query_info, {"userId": w.ACTOR, "orgId": w.ORG}, None, logging.getLogger("people.gate"),
        None, None, None, None, None, None, None, "react", has_sql_connector=False,
    )
    state["config_service"] = config
    return AgentContext.from_chat_state(state)


ASSEMBLIES = {"harness": _harness_context, "classic": _classic_context}


async def _offered(assembly: str, agent: dict[str, Any], config: FakeConfigurationService) -> set[str]:
    context = await ASSEMBLIES[assembly](agent, config)
    registry = await PipesHubToolLoader().load(context)
    return {name for name in registry.names() if name.startswith("jira__")}


@pytest.mark.parametrize("assembly", sorted(ASSEMBLIES))
class TestAServiceAccountAgent:
    async def test_an_enumerate_tool_is_held_until_an_admin_confirms_the_agent(
        self, factory: _RecordingFactory, assembly: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.INFO):
            offered = await _offered(assembly, _agent(service=True), _config())

        assert LIST_USERS not in offered
        assert {SEARCH_ISSUES, SEARCH_USERS} <= offered
        assert set(factory.tokens) == {AGENT_TOKEN}
        line = logged_line(caplog.records, logging.INFO, "toolset.people_lists_held")
        assert getattr(line, "reason", None) == "not_confirmed"

    async def test_a_confirmed_agent_offers_the_enumerate_tool_its_list_names(
        self, factory: _RecordingFactory, assembly: str,
    ) -> None:
        offered = await _offered(assembly, _agent(service=True), _config(confirmed=True))

        assert {SEARCH_ISSUES, SEARCH_USERS, LIST_USERS} <= offered

    async def test_a_confirmation_covers_only_the_tools_selected_when_it_was_given(
        self, factory: _RecordingFactory, assembly: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The run's list names a listing tool the admin did not see (a published version older than the
        confirmed draft, or a list changed since): it stays held, and the tools the admin saw still run."""
        config = _config(confirmed=True, confirmed_tools=["search_issues", "search_users"])
        with caplog.at_level(logging.INFO):
            offered = await _offered(assembly, _agent(service=True), config)

        assert LIST_USERS not in offered
        assert {SEARCH_ISSUES, SEARCH_USERS} <= offered
        line = logged_line(caplog.records, logging.INFO, "toolset.people_lists_held")
        assert getattr(line, "reason", None) == "not_confirmed"

    async def test_a_confirmation_given_on_another_instance_covers_none_of_its_tools(
        self, factory: _RecordingFactory, assembly: str,
    ) -> None:
        """The agent's Jira entry now binds an instance the admin did not confirm (an editor swapped it where
        editors may change tools): that instance runs with another account, so its listing tool stays held."""
        config = _config(confirmed=True, confirmed_instance="jira-instance-confirmed-earlier")
        offered = await _offered(assembly, _agent(service=True), config)

        assert LIST_USERS not in offered
        assert {SEARCH_ISSUES, SEARCH_USERS} <= offered

    async def test_a_confirmation_given_over_another_credential_covers_none_of_its_listing_tools(
        self, factory: _RecordingFactory, assembly: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Someone who is not an admin set the credential after the admin confirmed, and the run reads the
        confirmation before it is retired (or its retirement failed): the run's client holds an account no admin
        reviewed, so its listing tool stays held."""
        config = _config(confirmed=True, confirmed_version="v-1", credential_version="v-2")
        with caplog.at_level(logging.INFO):
            offered = await _offered(assembly, _agent(service=True), config)

        assert LIST_USERS not in offered
        assert {SEARCH_ISSUES, SEARCH_USERS} <= offered
        assert set(factory.tokens) == {AGENT_TOKEN}
        line = logged_line(caplog.records, logging.INFO, "toolset.people_lists_held")
        assert getattr(line, "reason", None) == "credential_not_confirmed"

    async def test_a_credential_an_admin_set_after_the_confirmation_is_covered(
        self, factory: _RecordingFactory, assembly: str,
    ) -> None:
        config = _config(confirmed=True, confirmed_version="v-1", credential_version="v-2", set_by_admin=True)
        offered = await _offered(assembly, _agent(service=True), config)

        assert {SEARCH_ISSUES, SEARCH_USERS, LIST_USERS} <= offered

    async def test_a_confirmation_that_names_no_credential_covers_none(
        self, factory: _RecordingFactory, assembly: str,
    ) -> None:
        config = _config(confirmed=True)
        stored = await config.get_config(f"/services/agent-tool-confirmations/{w.ORG}/{w.AGENT}")
        config.put(f"/services/agent-tool-confirmations/{w.ORG}/{w.AGENT}", {
            k: v for k, v in stored.items() if k != "credentials"
        })
        offered = await _offered(assembly, _agent(service=True), config)

        assert LIST_USERS not in offered


SECOND = "inst-77"


@pytest.mark.parametrize("assembly", sorted(ASSEMBLIES))
async def test_a_listing_tool_picked_on_one_instance_is_not_offered_on_another(
    factory: _RecordingFactory, assembly: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two Jira instances, each its own account: the admin confirmed list_users picked on the first. The second's
    entry picks only search_issues, so it is offered neither list_users nor the first's other picks."""
    from harness_core.tool_identity import connector_tool_name

    monkeypatch.setenv("INSTANCE_TOOL_IDS", "true")

    def entry(instance: str, tools: list[str]) -> dict[str, Any]:
        return {
            "name": "jira", "instanceId": instance, "instanceName": instance, "displayName": "Jira",
            "tools": [{"name": n, "fullName": f"jira.{n}"} for n in tools],
        }

    agent = w.agent_doc(
        isServiceAccount=True, createdBy=CREATOR, mcpServers=[], knowledge=[],
        toolsets=[entry(w.JIRA, ["list_users", "search_users"]), entry(SECOND, ["search_issues"])],
    )
    config = _config()
    config.put("/services/toolset-instances", [{"_id": i, "orgId": w.ORG, "toolsetType": "jira"} for i in (w.JIRA, SECOND)])
    config.put(f"/services/agent-tool-confirmations/{w.ORG}/{w.AGENT}", {
        "confirmedBy": "admin-1", "confirmedAt": 1,
        "tools": {"jira": ["list_users", "search_issues", "search_users"]}, "instances": {"jira": [w.JIRA, SECOND]},
        "instanceTools": {w.JIRA: ["list_users", "search_users"], SECOND: ["search_issues"]},
        "credentials": {w.JIRA: "v-1", SECOND: "v-1"},
    })
    context = await ASSEMBLIES[assembly](agent, config)
    names = set((await PipesHubToolLoader().load(context)).names())

    def tool(instance: str, name: str) -> str:
        return connector_tool_name("jira", instance, name, shared=True)

    assert {tool(w.JIRA, "list_users"), tool(w.JIRA, "search_users"), tool(SECOND, "search_issues")} <= names
    assert tool(SECOND, "list_users") not in names
    assert tool(SECOND, "search_users") not in names


def _entry(instance: str, tools: list[str]) -> dict[str, Any]:
    return {
        "name": "jira", "instanceId": instance, "instanceName": instance, "displayName": "Jira",
        "tools": [{"name": n, "fullName": f"jira.{n}"} for n in tools],
    }


@pytest.mark.parametrize("assembly", sorted(ASSEMBLIES))
async def test_the_types_toolset_offers_only_the_picks_of_the_instance_whose_credential_it_runs_with(
    factory: _RecordingFactory, assembly: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without per-instance tools, the type's one toolset runs with the first instance's credential: a tool picked
    only on the second instance's entry would run under an account it was never picked for, so it is not offered."""
    monkeypatch.setenv("INSTANCE_TOOL_IDS", "false")
    agent = w.agent_doc(
        isServiceAccount=True, createdBy=CREATOR, mcpServers=[], knowledge=[],
        toolsets=[_entry(w.JIRA, ["search_issues"]), _entry(SECOND, ["search_users"])],
    )
    config = _config()
    config.put("/services/toolset-instances", [{"_id": i, "orgId": w.ORG, "toolsetType": "jira"} for i in (w.JIRA, SECOND)])

    offered = await _offered(assembly, agent, config)

    assert SEARCH_ISSUES in offered
    assert SEARCH_USERS not in offered


async def test_an_entry_without_tools_does_not_hide_a_listing_tool_another_entry_names(
    factory: _RecordingFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the chat path one entry names list_users and another entry for the same instance names no tools (all of
    them): the admin confirmed list_users, so it is offered beside the rest."""
    monkeypatch.setenv("INSTANCE_TOOL_IDS", "false")
    agent = w.agent_doc(
        isServiceAccount=True, createdBy=CREATOR, mcpServers=[], knowledge=[],
        toolsets=[_entry(w.JIRA, ["list_users"]), _entry(w.JIRA, [])],
    )
    config = _config(confirmed=True, confirmed_tools=["list_users"])

    offered = await _offered("classic", agent, config)

    assert {LIST_USERS, SEARCH_ISSUES, SEARCH_USERS} <= offered


async def test_an_entry_without_tools_does_not_offer_a_listing_tool_only_an_older_confirmation_names(
    factory: _RecordingFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin confirmed list_users when the agent named it; the list now names only search_issues, beside an entry
    with no tools (all of them). list_users stays held: no entry names it now."""
    monkeypatch.setenv("INSTANCE_TOOL_IDS", "false")
    agent = w.agent_doc(
        isServiceAccount=True, createdBy=CREATOR, mcpServers=[], knowledge=[],
        toolsets=[_entry(w.JIRA, ["search_issues"]), _entry(w.JIRA, [])],
    )
    config = _config(confirmed=True, confirmed_tools=["list_users", "search_issues"])

    offered = await _offered("classic", agent, config)

    assert LIST_USERS not in offered
    assert {SEARCH_ISSUES, SEARCH_USERS} <= offered


async def test_an_enumerate_tool_is_never_offered_by_default(factory: _RecordingFactory) -> None:
    """On the chat path an entry saved without tools loads all of its toolset's tools: never those that list people.

    The durable worker drops an entry that names no tools before loading, so only the chat path reaches this case.
    """
    offered = await _offered("classic", _agent(service=True, tools=[]), _config(confirmed=True))

    assert LIST_USERS not in offered
    assert {SEARCH_ISSUES, SEARCH_USERS} <= offered


@pytest.mark.parametrize("assembly", sorted(ASSEMBLIES))
async def test_a_normal_agent_is_unchanged(factory: _RecordingFactory, assembly: str) -> None:
    """Every picked tool, people lists included, built with the asker's own token; no confirmation is read."""
    config = _config()
    reads: list[str] = []
    original = config.get_config

    async def recording(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        reads.append(key)
        return await original(key, *args, **kwargs)

    config.get_config = recording  # type: ignore[method-assign]
    offered = await _offered(assembly, _agent(service=False), config)

    assert {SEARCH_ISSUES, SEARCH_USERS, LIST_USERS} <= offered
    assert set(factory.tokens) == {ASKER_TOKEN}
    assert not [key for key in reads if "agent-tool-confirmations" in key]


@pytest.mark.parametrize("assembly", sorted(ASSEMBLIES))
async def test_a_confirmation_that_cannot_be_read_offers_none_of_the_toolset(
    factory: _RecordingFactory, assembly: str,
) -> None:
    """T4: an outage of the confirmation read is an error for the toolset, never "confirmed"."""
    config = _config()
    original = config.get_config

    async def failing(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if "agent-tool-confirmations" in key:
            raise ConnectionError("store down")
        return await original(key, *args, **kwargs)

    config.get_config = failing  # type: ignore[method-assign]
    context = await ASSEMBLIES[assembly](_agent(service=True), config)
    registry = await PipesHubToolLoader().load(context)

    assert LIST_USERS not in set(registry.names())
    assert context.toolset_load_failures.get("jira") == "error"


def test_the_shipped_toolsets_declare_only_known_people_classes() -> None:
    """Every ``people`` tag on a shipped tool is ``resolve`` or ``enumerate``; the gate knows no other value."""
    from tests.support.toolset_registry import discovered_toolsets

    seen: dict[str, str] = {}
    for name, meta in discovered_toolsets().items():
        for entry in meta.get("tools") or []:
            for tag in entry.get("tags") or []:
                if isinstance(tag, dict) and tag.get("key") == "people":
                    seen[f"{name}.{entry.get('name')}"] = str(tag.get("value"))
    assert seen, "the people tools declare their class"
    assert set(seen.values()) <= {"resolve", "enumerate"}
    for listing in ("slack.get_users_list", "slack.get_channel_members", "lumos.list_users", "lumos.list_access_requests"):
        assert seen.get(listing) == "enumerate", listing


def test_a_tool_that_reads_every_teams_members_lists_people() -> None:
    """Linear's toolset is not discovered yet; its team listing reads every member of every team, so it carries the
    class for the day it is."""
    from app.agent_loop_lib.tools.decorators import TOOL_META_ATTR
    from app.agents.actions.linear.linear import Linear

    tags = getattr(Linear.get_teams, TOOL_META_ATTR).tags
    assert Tag("people", "enumerate") in tags


@pytest.mark.parametrize("assembly", sorted(ASSEMBLIES))
async def test_a_held_tool_is_recorded_and_the_model_told_it_waits(factory: _RecordingFactory, assembly: str) -> None:
    context = await ASSEMBLIES[assembly](_agent(service=True), _config())
    await PipesHubToolLoader().load(context)

    assert [(path, reason) for _, path, reason in context.held_tools] == [("/tools/jira/list_users", "not_confirmed")]
    note = confirmation_note(context)
    assert "list_users" in note and "search_issues" not in note
    assert note in CompactPromptBuilder(held_note=note).build_blocks(None, None, None, [], {})[1]  # type: ignore[arg-type]


@pytest.mark.parametrize("assembly", sorted(ASSEMBLIES))
async def test_a_confirmation_taken_back_after_the_load_refuses_the_next_call(
    factory: _RecordingFactory, assembly: str,
) -> None:
    config = _config(confirmed=True)
    context = await ASSEMBLIES[assembly](_agent(service=True), config)
    registry = await PipesHubToolLoader().load(context)
    assert not context.held_tools and not confirmation_note(context)
    listing = registry.resolve_by_name(LIST_USERS)
    assert (await listing.execute()).success

    await config.delete_config(f"/services/agent-tool-confirmations/{w.ORG}/{w.AGENT}")

    with pytest.raises(ToolFailure) as refused:
        await listing.execute()
    assert "administrator to confirm" in str(refused.value)
    assert (await registry.resolve_by_name(SEARCH_USERS).execute()).success
