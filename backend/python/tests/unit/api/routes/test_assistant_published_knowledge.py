"""A collection published to the person is one of the assistant's sources, so a chat turn searches it as a direct search
does. The publications are real, over the in-memory directory; the graph is a table."""

from __future__ import annotations

import asyncio
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.chat_modes.attachments import ResolvedAttachments
from app.agents.chat_modes.policy import resolve_chat_mode_policy
from app.agents.chat_modes.setup import _turn_filters, refuse_unreadable_scope
from app.api.routes import (
    agent as agent_routes,
)
from app.api.routes import (
    toolsets,  # noqa: F401  loaded before a test replaces KnowledgePublications, which its imports annotate with
)
from app.config.constants.arangodb import CollectionNames, Connectors
from app.harness.knowledge.directory import GraphPublicationDirectory
from app.harness.knowledge.service import Container, KnowledgePublications
from app.modules.agents.knowledge_scope import resolve_agent_filters
from app.modules.retrieval import selection_scope
from app.services.graph_db.interface.graph_db_provider import (
    STRICT_SCOPE_FILTER_KEY,
    AccessibleContainers,
)
from harness_core.knowledge.publications import Principal
from tests.support.knowledge_publications import NOW, ORG, publications_over, publish

KB = Connectors.KNOWLEDGE_BASE.value
APPS = {
    "own-kb": {"id": "own-kb", "type": KB, "name": "Own notes"},
    "pub-kb": {"id": "pub-kb", "type": KB, "name": "Kiln manual"},
    "hidden-kb": {"id": "hidden-kb", "type": KB, "name": "Project files", "isHidden": True},
    "wiki": {"id": "wiki", "type": "WIKI", "name": "Wiki"},
}
#: A part of the collection "pub-kb": its connector is the collection.
PART = Container("recordGroups/part", "recordGroups", "part", "pub-kb")


def _graph() -> AsyncMock:
    async def document(key: str, collection: str, **_: object) -> dict | None:
        return APPS.get(key) if collection == CollectionNames.APPS.value else None

    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
    graph.list_user_knowledge_bases = AsyncMock(return_value=([{"id": "own-kb", "name": "Own notes"}], 1, None))
    graph.get_gated_apps = AsyncMock(return_value=[])
    graph.get_document = AsyncMock(side_effect=document)
    graph.get_accessible_containers = AsyncMock(return_value=AccessibleContainers())
    return graph


@pytest.fixture
def graph() -> AsyncMock:
    return _graph()


@pytest.fixture
def publications(graph: AsyncMock, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    service = publications_over(graph, {**{f"apps/{key}": {f"r-{key}"} for key in APPS}, PART.id: {"r-part"}})
    whole = service.container

    async def container(org_id: str, qualified: str) -> Container | None:
        return PART if qualified == PART.id else await whole(org_id, qualified)

    service.container = container
    monkeypatch.setattr("app.harness.knowledge.service.KnowledgePublications", lambda *_: service)
    monkeypatch.setattr(agent_routes, "KnowledgePublications", lambda *_: service, raising=False)
    return service


async def _knowledge(graph: AsyncMock, user: str = "alice") -> list[dict]:
    with patch("app.api.routes.toolsets.get_authenticated_toolsets", new_callable=AsyncMock, return_value=([], {})):
        agent, _ = await agent_routes.get_assistant_agent(
            user, ORG, AsyncMock(), graph, None, MagicMock(), actions_enabled=False, mcp_enabled=False,
        )
    return agent["knowledge"]


def _ids(knowledge: list[dict]) -> list[str]:
    return [k["connectorId"] for k in knowledge]


@pytest.mark.parametrize("requested", [{}, {"apps": ["pub-kb"]}, {"kb": ["pub-kb"]}, {"apps": ["pub-kb"], "kb": ["pub-kb"]}])
async def test_a_turn_searches_the_published_collection(graph, publications, requested: dict) -> None:
    await publish(publications, "apps/pub-kb", {"alice"}, "answer_only", pid="p1")
    knowledge = await _knowledge(graph)
    filters = resolve_agent_filters(knowledge, requested, is_universal_agent=True).filters

    kept = agent_routes._filter_knowledge_by_enabled_sources(knowledge, filters)
    assert "pub-kb" in _ids(kept)
    admitted = await publications.published_map(Principal(org_id=ORG, user_id="alice"), filters)
    assert set(admitted) == {"v-r-pub-kb"}


async def test_the_entry_is_a_collection_and_does_not_show_its_name(graph, publications) -> None:
    await publish(publications, "apps/pub-kb", {"alice"}, "answer_only", pid="p1")
    (entry,) = [k for k in await _knowledge(graph) if k["connectorId"] == "pub-kb"]
    assert entry["type"] == KB
    assert "Kiln manual" not in str(entry)


async def test_a_turn_that_picks_another_source_leaves_the_published_one_out(graph, publications) -> None:
    await publish(publications, "apps/pub-kb", {"alice"}, "answer_only", pid="p1")
    knowledge = await _knowledge(graph)
    filters = resolve_agent_filters(knowledge, {"kb": ["own-kb"]}, is_universal_agent=True).filters
    assert _ids(agent_routes._filter_knowledge_by_enabled_sources(knowledge, filters)) == ["own-kb"]


async def test_only_the_audience_gets_it(graph, publications) -> None:
    await publish(publications, "apps/pub-kb", {"bob"}, "full", pid="p1")
    assert _ids(await _knowledge(graph)) == ["own-kb"]


async def test_an_expired_or_revoked_publication_is_no_source(graph, publications) -> None:
    await publish(publications, "apps/pub-kb", {"alice"}, "full", pid="p1", expires=NOW - 1)
    await publish(publications, "apps/pub-kb", {"alice"}, "full", pid="p2")
    await publications.directory.revoke(ORG, "p2", by="owner", now_ms=NOW)
    assert _ids(await _knowledge(graph)) == ["own-kb"]


async def test_with_publications_off_nothing_is_added(graph, publications) -> None:
    await publish(publications, "apps/pub-kb", {"alice"}, "full", pid="p1")
    publications.enabled = AsyncMock(return_value=False)
    assert _ids(await _knowledge(graph)) == ["own-kb"]


async def test_a_collection_already_listed_is_listed_once_under_its_name(graph, publications) -> None:
    await publish(publications, "apps/own-kb", {"alice"}, "full", pid="p1")
    assert [(k["connectorId"], k["name"]) for k in await _knowledge(graph)] == [("own-kb", "Own notes")]


@pytest.mark.parametrize("key", ["wiki", "hidden-kb"])
async def test_a_connector_or_a_hidden_collection_is_not_added(graph, publications, key: str) -> None:
    """The code tools take the assistant's apps as apps the person can open."""
    await publish(publications, f"apps/{key}", {"alice"}, "full", pid="p1")
    assert _ids(await _knowledge(graph)) == ["own-kb"]


async def test_a_published_part_of_a_collection_does_not_add_the_collection(graph, publications) -> None:
    await publish(publications, PART.id, {"alice"}, "full", pid="p1")
    assert [c.connector_id for c in await publications.containers_for("alice", ORG)] == ["pub-kb"]
    assert _ids(await _knowledge(graph)) == ["own-kb"]


async def test_a_failed_read_keeps_the_persons_own_sources(graph, publications) -> None:
    publications.enabled = AsyncMock(side_effect=RuntimeError("store unreachable"))
    assert _ids(await _knowledge(graph)) == ["own-kb"]


async def test_a_slow_read_does_not_hold_the_turn(graph, publications, monkeypatch) -> None:
    monkeypatch.setattr(agent_routes, "PUBLISHED_COLLECTIONS_SECONDS", 0.01, raising=False)
    publications.collections_for = lambda *_: asyncio.sleep(2, result=["pub-kb"])
    assert _ids(await _knowledge(graph)) == ["own-kb"]


async def test_a_connected_apps_limit_leaves_it_out(graph, publications) -> None:
    await publish(publications, "apps/pub-kb", {"alice"}, "full", pid="p1")
    limit = {"apps": ["own-kb"]}
    knowledge = await _knowledge(graph)
    with patch.object(agent_routes, "connection_coverage", AsyncMock(return_value=({"own-kb"}, set()))):
        kept = await agent_routes._knowledge_within_connection(graph, "alice", ORG, knowledge, limit)
    assert _ids(kept) == ["own-kb"]


async def _turn_of_a_person_with_no_own_source(graph: AsyncMock) -> dict:
    graph.list_user_knowledge_bases = AsyncMock(return_value=([], 0, None))
    return resolve_agent_filters(await _knowledge(graph), {}, is_universal_agent=True).filters


async def test_a_person_with_only_the_publication_is_not_refused(graph, publications) -> None:
    for number, key in enumerate(("pub-kb", "hidden-kb", "wiki")):
        await publish(publications, f"apps/{key}", {"alice"}, "answer_only", pid=f"p{number}")
    filters = await _turn_of_a_person_with_no_own_source(graph)
    assert await selection_scope.unreadable_scope_error(graph, "alice", ORG, filters) is None
    admitted = await publications.published_map(Principal(org_id=ORG, user_id="alice"), filters)
    assert set(admitted) == {"v-r-pub-kb"}


@pytest.mark.parametrize("filters", [None, {}, {"apps": [], "kb": []}])
async def test_a_quick_search_that_picks_nothing_is_not_refused(graph, publications, filters: dict | None) -> None:
    """The search-only modes send the request's own filters, which name no source when none is picked."""
    await publish(publications, "apps/pub-kb", {"alice"}, "answer_only", pid="p1")
    query = {"filters": filters}
    got = await _turn_filters(
        query, {"userId": "alice"}, ORG, resolve_chat_mode_policy("internal_search"), graph, ResolvedAttachments(), MagicMock(),
    )
    assert set(await publications.published_map(Principal(org_id=ORG, user_id="alice"), got)) == {"v-r-pub-kb"}
    for user, sent in (("bob", filters), ("alice", {**(filters or {}), STRICT_SCOPE_FILTER_KEY: True})):
        refused = await selection_scope.unreadable_scope_error(graph, user, ORG, sent)
        assert refused is not None and refused[0] == "accessible_records_not_found"


@pytest.mark.parametrize("read", ["get_user_by_user_id", "get_user_teams", "get_nodes_by_filters", "get_document"])
async def test_a_failed_read_refuses_nobody(graph, publications, read: str) -> None:
    """The stores answer a failed read as if nothing were there, unless they are asked to raise."""
    async def down(*_: object, raise_on_error: bool = False, **__: object) -> object:
        if raise_on_error:
            raise RuntimeError("store unreachable")
        return {"get_user_teams": ([], 0), "get_nodes_by_filters": []}.get(read)

    await publish(publications, "apps/pub-kb", {"alice"}, "answer_only", pid="p1")
    publications.directory = GraphPublicationDirectory(graph)
    publications.principal = partial(KnowledgePublications.principal, publications)
    graph.get_user_teams = AsyncMock(return_value=([], 0))
    graph.get_nodes_by_filters = AsyncMock(return_value=[{
        "id": "p1", "orgId": ORG, "containerId": "apps/pub-kb", "audienceUserIds": ["alice"], "mode": "answer_only",
        "createdBy": "owner", "createdAtTimestamp": NOW,
    }])
    assert await selection_scope.unreadable_scope_error(graph, "alice", ORG, {}) is None
    setattr(graph, read, AsyncMock(side_effect=down))
    with pytest.raises(RuntimeError):
        await selection_scope.unreadable_scope_error(graph, "alice", ORG, {})
    await refuse_unreadable_scope(graph, {"userId": "alice"}, ORG, {}, MagicMock())  # the turn still runs


@pytest.mark.parametrize("container", ["apps/hidden-kb", "apps/wiki", PART.id])
async def test_a_turn_with_no_source_is_refused_whatever_else_is_published(graph, publications, container: str) -> None:
    await publish(publications, container, {"alice"}, "answer_only", pid="p1")
    refused = await selection_scope.unreadable_scope_error(
        graph, "alice", ORG, await _turn_of_a_person_with_no_own_source(graph),
    )
    assert refused is not None and refused[0] == "accessible_records_not_found"


@pytest.mark.parametrize(("user", "filters"), [("bob", {}), ("alice", {"kb": ["own-kb"]})])
async def test_a_turn_no_publication_reaches_is_still_refused(graph, publications, user: str, filters: dict) -> None:
    await publish(publications, "apps/pub-kb", {"alice"}, "answer_only", pid="p1")
    refused = await selection_scope.unreadable_scope_error(graph, user, ORG, filters)
    assert refused is not None and refused[0] == "accessible_records_not_found"
