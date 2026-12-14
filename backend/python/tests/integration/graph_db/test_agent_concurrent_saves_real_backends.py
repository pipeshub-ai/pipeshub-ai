"""Saves of one agent at the same moment, on real graph stores.

Each save replaces the agent's toolsets, so concurrent saves delete and write the same links, and
Neo4j aborts one transaction of a pair with `DeadlockDetected`. A save that loses runs its step
again; it never fails the request with the store's error, and the agent ends with one whole set.

Needs the same Neo4j / ArangoDB connection settings as the other real-store tests in this folder
(`tests/integration/real_graph.py`): skipped where no store is configured, failed where one is
configured and cannot be used.
"""
from __future__ import annotations

import asyncio
import logging
import random
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.modules.agents.service.agent_service import AgentService
from app.modules.agents.service.errors import ConcurrentSaveError, PermissionDeniedError
from app.modules.agents.service.models import AgentActor, AgentPatch, AgentSpec
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.agent_routes import FakeConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
USERS = CollectionNames.USERS.value
AGENTS = CollectionNames.AGENT_INSTANCES.value
SAVES = 8
AGENT_COUNT = 6
C = CollectionNames
log = logging.getLogger("agent-concurrent-saves")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    try:
        provider = await (connect_neo4j(log, monkeypatch) if request.param == "neo4j" else connect_arango(log, "agent_saves_it"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    if (disconnect := getattr(provider, "disconnect", None)) is not None:
        await disconnect()


def _toolsets(i: int) -> list[dict[str, object]]:
    return [{"name": f"set{i}", "tools": [{"name": "search"}, {"name": "send"}]}]


async def test_concurrent_saves_of_one_agent_all_answer_and_leave_one_whole_set(graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:10]
    org = run.rjust(24, "0")
    user = f"alice-{run}"
    actor = AgentActor(user_key=user, user_id=f"uid-{user}", org_id=org)
    service = AgentService(graph, FakeConfigService(), log)  # type: ignore[arg-type]
    with for_org(org, job="test"):
        await graph.batch_upsert_nodes([{
            "_key": user, "userId": actor.user_id, "orgId": org, "email": f"{user}@example.com",
            "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], USERS)
        created = await service.create(actor, AgentSpec.model_validate({"name": "Racer", "toolsets": _toolsets(-1)}))
        agent_id = f"{AGENTS}/{created.agent_key}"

        results = await asyncio.gather(
            *(service.update(actor, created.agent_key, AgentPatch.model_validate({"toolsets": _toolsets(i)}))
              for i in range(SAVES)),
            return_exceptions=True,
        )

        unexpected = [type(r).__name__ for r in results if isinstance(r, BaseException) and not isinstance(r, ConcurrentSaveError)]
        assert unexpected == []
        assert sum(isinstance(r, dict) for r in results) >= 1
        linked = await graph.get_edges_from_node(agent_id, CollectionNames.AGENT_HAS_TOOLSET.value)
        assert len(linked) == 1
        tools = await graph.get_edges_from_node(linked[0]["_to"], CollectionNames.TOOLSET_HAS_TOOL.value)
        assert len(tools) == 2


async def _seed_org(graph: IGraphDBProvider, org: str, users: dict[str, str], apps: list[str]) -> None:
    """An org, its people and two team connectors an agent may take as knowledge."""
    await graph.batch_upsert_nodes(
        [{"id": org, "accountType": "enterprise", "name": "Saves", "isActive": True,
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], collection=C.ORGS.value,
    )
    await graph.batch_upsert_nodes(
        [{"id": key, "userId": f"uid-{key}", "orgId": org, "email": f"{key}@example.com", "isActive": True,
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for key in users.values()], collection=USERS,
    )
    await graph.batch_create_edges(
        [{"from_id": key, "from_collection": USERS, "to_id": org, "to_collection": C.ORGS.value,
          "entityType": "ORGANIZATION", "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for key in users.values()],
        collection=C.BELONGS_TO.value,
    )
    await graph.batch_upsert_nodes(
        [{"id": app, "name": f"Drive {n}", "type": "Drive", "appGroup": "Google Workspace", "scope": "team",
          "isActive": True, "isConfigured": True, "orgId": org, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
         for n, app in enumerate(apps)], collection=C.APPS.value,
    )
    await graph.batch_create_edges(
        [{"from_id": org, "from_collection": C.ORGS.value, "to_id": app, "to_collection": C.APPS.value,
          "createdAtTimestamp": 1} for app in apps], collection=C.ORG_APP_RELATION.value,
    )


async def test_many_agents_saved_every_way_at_once_stay_whole_shared_and_readable(graph: IGraphDBProvider) -> None:
    """Several agents, each saved at the same moment in every way the builder saves one: its toolsets, its
    knowledge, its name, its MCP servers and skills, sharing it with the org (twice), and all of it at once.
    Every save answers; each agent ends with one whole set of each, readable as a run reads it, shared once,
    still the owner's to edit and not the member's; unsharing it then takes the member's access away."""
    run = uuid.uuid4().hex[:10]
    org = run.rjust(24, "0")
    users = {"alice": f"alice-{run}", "bob": f"bob-{run}"}
    apps = [f"drive1-{run}", f"drive2-{run}"]
    alice = AgentActor(user_key=users["alice"], user_id=f"uid-{users['alice']}", org_id=org)
    bob = AgentActor(user_key=users["bob"], user_id=f"uid-{users['bob']}", org_id=org)
    service = AgentService(graph, FakeConfigService(), log)  # type: ignore[arg-type]
    with for_org(org, job="test"):
        await _seed_org(graph, org, users, apps)
        created = [
            await service.create(alice, AgentSpec.model_validate(
                {"name": f"Agent {n}", "toolsets": _toolsets(-1), "knowledge": [{"connectorId": apps[0]}]},
            ))
            for n in range(AGENT_COUNT)
        ]
        names = {"Renamed", "Both"} | {f"Agent {n}" for n in range(AGENT_COUNT)}
        saves = [
            {"toolsets": _toolsets(0)}, {"toolsets": _toolsets(1)},
            {"knowledge": [{"connectorId": apps[0]}]}, {"knowledge": [{"connectorId": apps[1]}]},
            {"name": "Renamed"}, {"mcpServers": []}, {"skills": []},
            {"shareWithOrg": True}, {"shareWithOrg": True},
            {"name": "Both", "toolsets": _toolsets(2), "knowledge": [{"connectorId": apps[1]}]},
        ]
        jobs = [(a.agent_key, body) for a in created for body in saves]
        random.Random(run).shuffle(jobs)

        results = await asyncio.gather(
            *(service.update(alice, key, AgentPatch.model_validate(body)) for key, body in jobs),
            return_exceptions=True,
        )

        unexpected = [type(r).__name__ for r in results if isinstance(r, BaseException) and not isinstance(r, ConcurrentSaveError)]
        assert unexpected == []
        assert sum(isinstance(r, dict) for r in results) >= len(jobs) // 2
        for agent in created:
            agent_id = f"{AGENTS}/{agent.agent_key}"
            toolsets = await graph.get_edges_from_node(agent_id, C.AGENT_HAS_TOOLSET.value)
            assert len(toolsets) == 1
            assert len(await graph.get_edges_from_node(toolsets[0]["_to"], C.TOOLSET_HAS_TOOL.value)) == 2
            assert len(await graph.get_edges_from_node(agent_id, C.AGENT_HAS_KNOWLEDGE.value)) == 1
            org_grants = [e for e in await graph.get_edges_to_node(agent_id, C.PERMISSION.value) if e.get("type") == "ORG"]
            assert len(org_grants) == 1
            read = await graph.get_agent(agent.agent_key, org, raise_on_error=True)
            assert read is not None and read["name"] in names
            assert len(read.get("toolsets") or []) == 1 and len(read.get("knowledge") or []) == 1
            owner = await graph.check_agent_permission(agent.agent_key, users["alice"], org, raise_on_error=True)
            member = await graph.check_agent_permission(agent.agent_key, users["bob"], org, raise_on_error=True)
            assert owner is not None and owner.get("can_edit") is True
            assert member is not None and not member.get("can_edit")

        with pytest.raises(PermissionDeniedError):
            await service.update(bob, created[0].agent_key, AgentPatch.model_validate({"name": "Not mine"}))
        await service.update(alice, created[0].agent_key, AgentPatch.model_validate({"shareWithOrg": False}))
        assert await graph.check_agent_permission(created[0].agent_key, users["bob"], org, raise_on_error=True) is None
        assert await graph.check_agent_permission(created[1].agent_key, users["bob"], org, raise_on_error=True) is not None
