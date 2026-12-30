"""An agent's published version gives the skill it was published with: a skill created later under the same name is
another skill, given once the agent assigns it and is published again."""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agent_loop_lib.modules.providers.skills.base import SkillSource
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.agent_loop.skills.builtin_seeder import SEED_IDENTITY
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.agents.agent_loop.skills_wiring import build_skill_manager
from app.agents.run_definition import build_run_definition, with_offered_skills
from app.agents.versions import (
    REPLACED_SKILLS_FIELD,
    AgentVersion,
    AgentVersionStore,
    agent_definition,
    definition_digest,
    pinned_agent,
    replaced_skills,
    without_replaced_skills,
)
from app.api.routes import agent as route
from app.config.constants.arangodb import CollectionNames
from tests.support.bound_org import bind_test_org
from tests.support.config_service import FakeConfigurationService
from tests.support.edition_defaults import create_skill_edges
from tests.unit.agents.agent_loop.skills.test_skill_visibility import (
    ALICE,
    BOB,
    ORG,
    _builtin_names,
    _catalog_names,
    _context,
    _skill_md,
    _UsersGraph,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import SimpleNamespace

AGENTS = CollectionNames.AGENT_INSTANCES.value
SKILLS = CollectionNames.AGENT_SKILLS.value
USERS = CollectionNames.USERS.value


class _AgentGraph(_UsersGraph):
    """The graph with one agent of Alice's, which ``get_agent`` answers with its linked skills as the providers do."""

    def __init__(self) -> None:
        super().__init__()
        for who in (ALICE, BOB):
            self._col(USERS)[who.key] = {"_key": who.key, "userId": who.user_id, "orgId": ORG}
        self._col(AGENTS)["agent-1"] = {"_key": "agent-1", "orgId": ORG, "createdBy": ALICE.key, "name": "Helper"}

    async def ensure_nodes(self, nodes: list[dict[str, Any]], collection: str, transaction: str | None = None) -> None:
        for node in nodes:
            self._col(collection).setdefault(node["id"], {**node, "_key": node["id"]})

    async def get_agent(self, agent_id: str, *_: object, **__: object) -> dict[str, Any]:
        edges = await self.get_edges_from_node(f"{AGENTS}/{agent_id}", CollectionNames.AGENT_HAS_SKILL.value)
        docs = [self._col(SKILLS).get(e["_to"].split("/", 1)[-1]) for e in edges]
        return {
            **self._col(AGENTS)[agent_id],
            "skills": [{f: d.get(f) for f in ("name", "description", "version", "status")} for d in docs if d],
        }


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    yield from bind_test_org(ORG)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every write a millisecond after the last, so no two share a time."""
    ticks = itertools.count(1_700_000_000_000)
    for module in ("app.agents.agent_loop.skills.graph_store", "app.agents.versions"):
        monkeypatch.setattr(f"{module}.get_epoch_timestamp_in_ms", lambda: next(ticks))


async def _names_in_chat(graph: _AgentGraph, who: SimpleNamespace = BOB) -> set[str]:
    """What the chat of the agent's published version lists of the custom skills, the way ``chat_stream`` builds it."""
    agent = await route.agent_for_chat(await graph.get_agent("agent-1"), graph, ORG, "agent-1", None, resolved=True)
    names = route._assigned_skill_names(agent)
    manager = await build_skill_manager(_context(graph, who, names, owner=ALICE), TransportRegistry())
    return await _catalog_names(manager) - _builtin_names()


async def _names_in_a_run(graph: _AgentGraph, version: int) -> set[str]:
    """What a run pinned to ``version`` is granted of the custom skills."""
    pinned = await AgentVersionStore(graph).get(ORG, "agent-1", version)
    assert pinned is not None
    agent = await without_replaced_skills(graph, ORG, pinned_agent(await graph.get_agent("agent-1"), pinned), pinned)
    granted = await with_offered_skills(
        build_run_definition(agent, agent_key="agent-1", actions_enabled=True, mcp_enabled=False, web_search_provider=None),
        graph, ORG, (BOB.user_id, BOB.key),
        enabled=True, replaced=agent.get(REPLACED_SKILLS_FIELD) or (),
    )
    return {s.name for s in granted.skills} - _builtin_names()


async def _publish(graph: _AgentGraph) -> tuple[AgentVersion, bool]:
    return await AgentVersionStore(graph).publish(
        ORG, "agent-1", await graph.get_agent("agent-1"), published_by=ALICE.user_id,
    )


async def _published_with_report(graph: _AgentGraph) -> GraphSkillStore:
    store = GraphSkillStore(graph, ORG, ALICE.key)
    await store.create_skill("report", _skill_md("report", "Alice's report"))
    await _assign(graph, "report")
    await _publish(graph)
    return store


async def _replace_report(store: GraphSkillStore) -> None:
    assert await store.delete_skill("report")
    await store.create_skill("report", _skill_md("report", "Alice's report"))


async def _assign(graph: _AgentGraph, *names: str) -> None:
    await create_skill_edges("agent-1", list(names), ALICE.key, graph, MagicMock())


async def test_a_version_gives_the_skill_it_was_published_with() -> None:
    graph = _AgentGraph()
    await _published_with_report(graph)
    assert await _names_in_chat(graph) == {"report"}
    assert await _names_in_a_run(graph, 1) == {"report"}


async def test_an_edited_skill_is_the_same_skill_whether_or_not_it_had_a_generation() -> None:
    graph = _AgentGraph()
    store = await _published_with_report(graph)
    graph._col(SKILLS)[f"{ORG}_report"].pop("generation")
    await store.update_skill("report", _skill_md("report", "Alice's report, reworded"))
    assert graph._col(SKILLS)[f"{ORG}_report"]["generation"]
    assert await _names_in_chat(graph) == {"report"}
    assert await _names_in_a_run(graph, 1) == {"report"}


async def test_a_skill_created_again_under_the_name_is_not_the_one_the_version_gives() -> None:
    graph = _AgentGraph()
    store = await _published_with_report(graph)
    await GraphSkillStore(graph, ORG, BOB.key).create_skill("bob-notes", _skill_md("bob-notes", "Bob's notes"))
    await _replace_report(store)

    assert (await graph.get_agent("agent-1"))["skills"] == []
    # Nor is Bob offered his own skills instead: the agent still has an assignment.
    assert await _names_in_chat(graph) == set()
    assert await _names_in_a_run(graph, 1) == set()


async def test_the_new_skill_is_given_once_assigned_and_published() -> None:
    graph = _AgentGraph()
    store = await _published_with_report(graph)
    await _replace_report(store)
    await _assign(graph, "report")
    draft = await graph.get_agent("agent-1")
    versions = AgentVersionStore(graph)
    latest = await versions.current(ORG, "agent-1", draft)
    assert latest.digest == definition_digest(agent_definition(draft))
    assert await versions.differs(ORG, latest, draft)

    version, created = await _publish(graph)
    assert (version.version, created) == (2, True)
    assert not await versions.differs(ORG, version, draft)
    assert (await _publish(graph))[1] is False
    assert await _names_in_chat(graph) == {"report"}
    assert await _names_in_a_run(graph, 1) == set()
    assert await _names_in_a_run(graph, 2) == {"report"}


async def test_a_reseeded_builtin_stays_assigned() -> None:
    graph = _AgentGraph()
    await _published_with_report(graph)
    graph._col(SKILLS)[f"{ORG}_report"].update(
        source=SkillSource.BUILTIN.value, createdBy=SEED_IDENTITY, createdAtTimestamp=1_900_000_000_000,
    )
    version = await AgentVersionStore(graph).get(ORG, "agent-1", 1)
    assert version is not None
    assert await replaced_skills(graph, ORG, version.definition, version) == frozenset()


async def test_a_failed_read_is_raised_and_another_orgs_document_is_not_read_as_ours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _AgentGraph()
    store = await _published_with_report(graph)
    await _replace_report(store)
    version = await AgentVersionStore(graph).get(ORG, "agent-1", 1)
    assert version is not None
    graph._col(SKILLS)[f"{ORG}_report"]["orgId"] = "org-2"
    assert await replaced_skills(graph, ORG, version.definition, version) == frozenset()

    async def down(*_: object, raise_on_error: bool = False, **__: object) -> list[dict]:
        if raise_on_error:
            raise ConnectionError("graph down")
        return []

    monkeypatch.setattr(graph, "get_nodes_by_field_in", down)
    with pytest.raises(ConnectionError):
        await _names_in_chat(graph)


async def test_a_rollback_does_not_link_the_new_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _AgentGraph()
    store = await _published_with_report(graph)
    await _replace_report(store)
    written: list[dict[str, Any]] = []

    async def write(_request: object, _agent: str, body: dict[str, Any], **_: object) -> None:
        written.append(body)

    async def access(*_: object, **__: object) -> tuple[dict[str, Any], dict[str, Any]]:
        services = {"graph_provider": graph, "config_service": FakeConfigurationService(), "logger": MagicMock()}
        return services, {"userId": ALICE.user_id, "orgId": ORG}

    monkeypatch.setattr(route, "_agent_access", access)
    monkeypatch.setattr(route, "_write_draft", write)
    monkeypatch.setattr(route, "directory_events", lambda _request: AsyncMock())
    request = MagicMock()
    request.body = AsyncMock(return_value=b"")
    await route.rollback_agent_version(request, "agent-1", 1)
    assert [body["skills"] for body in written] == [[]]


def _skill_clock(monkeypatch: pytest.MonkeyPatch, at: int) -> None:
    monkeypatch.setattr("app.agents.agent_loop.skills.graph_store.get_epoch_timestamp_in_ms", lambda: at)


AHEAD = 1_800_000_000_000


async def test_a_skill_written_by_a_clock_ahead_of_the_publishers_stays_in_its_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _AgentGraph()
    _skill_clock(monkeypatch, AHEAD)
    await _published_with_report(graph)
    assert await _names_in_chat(graph) == {"report"}
    assert await _names_in_a_run(graph, 1) == {"report"}
    assert (await _publish(graph))[1] is False


async def test_a_skill_created_after_the_draft_was_read_is_not_the_one_published(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _AgentGraph()
    store = GraphSkillStore(graph, ORG, ALICE.key)
    await store.create_skill("report", _skill_md("report", "Alice's report"))
    await _assign(graph, "report")
    draft = await graph.get_agent("agent-1")
    _skill_clock(monkeypatch, AHEAD)
    await _replace_report(store)
    version, _ = await AgentVersionStore(graph).publish(ORG, "agent-1", draft, published_by=ALICE.user_id)
    assert version.published_at < AHEAD
    assert await _names_in_chat(graph) == set()


async def test_a_chat_reads_its_skills_at_once_and_a_caller_without_skills_reads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _AgentGraph()
    store = GraphSkillStore(graph, ORG, ALICE.key)
    names = [f"skill-{i}" for i in range(12)]
    for name in names:
        await store.create_skill(name, _skill_md(name, "One of many"))
    await _assign(graph, *names)
    await _publish(graph)
    agent = await graph.get_agent("agent-1")
    reads: list[str] = []
    for method in ("get_document", "get_nodes_by_field_in"):
        read = getattr(graph, method)

        def counted(first: str, second: str, *args: object, _read: Any = read, _method: str = method, **kwargs: object) -> object:  # noqa: ANN401
            if SKILLS in (first, second):
                reads.append(_method)
            return _read(first, second, *args, **kwargs)

        monkeypatch.setattr(graph, method, counted)

    chat = await route.agent_for_chat(agent, graph, ORG, "agent-1", None, resolved=True)
    assert {s["name"] for s in chat["skills"]} == set(names)
    assert reads == ["get_nodes_by_field_in"]
    reads.clear()
    await route.agent_for_chat(agent, graph, ORG, "agent-1", None, resolved=True, skills=False)
    assert reads == []
