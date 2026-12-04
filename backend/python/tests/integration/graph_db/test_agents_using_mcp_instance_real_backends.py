"""The agents that use an MCP server instance, on a real Neo4j and ArangoDB: each live, attached agent of the caller's org
once, with its key and name, and never an agent of another org (an agent's org is its creator's). The answer names the
agents that lose a server when an unreadable one is deleted. The PostgreSQL provider runs the same reads in
``postgres/test_other_reads.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "agents_using_mcp_instance_it"
ORGS, USERS = CollectionNames.ORGS.value, CollectionNames.USERS.value
AGENTS, SERVERS, HAS_SERVER = (
    CollectionNames.AGENT_INSTANCES.value, CollectionNames.AGENT_MCP_SERVERS.value, CollectionNames.AGENT_HAS_MCP_SERVER.value,
)

logger = logging.getLogger("agents-using-mcp-instance-it")


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, dict[str, str]]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        run = uuid.uuid4().hex[:10]
        names = ("org", "org2", "owner", "outsider", "a1", "a2", "dead", "other", "foreign", "s1", "s2", "s3", "s4", "instance", "instance2")
        ids = {k: f"{k}-mcpuse-{run}" for k in names}
        seeded = {ORGS: [ids["org"], ids["org2"]], USERS: [ids["owner"], ids["outsider"]],
                  AGENTS: [ids[k] for k in ("a1", "a2", "dead", "other", "foreign")], SERVERS: [ids[k] for k in ("s1", "s2", "s3", "s4")]}

        async def remove() -> None:
            for coll, keys in seeded.items():
                with contextlib.suppress(Exception):
                    await graph.delete_nodes_and_edges(keys, coll)
        cleanup.push_async_callback(remove)
        now = get_epoch_timestamp_in_ms()
        assert await graph.batch_upsert_nodes([{"_key": ids[o], "accountType": "individual", "isActive": True, "name": o} for o in ("org", "org2")], ORGS)
        assert await graph.batch_upsert_nodes([
            {"_key": ids["owner"], "userId": f"uid-{ids['owner']}", "orgId": ids["org"], "email": f"owner-{run}@example.com", "isActive": True},
            {"_key": ids["outsider"], "userId": f"uid-{ids['outsider']}", "orgId": ids["org2"], "email": f"out-{run}@example.com", "isActive": True},
        ], USERS)
        agent = {"description": "d", "startMessage": "s", "systemPrompt": "p", "models": [], "createdAtTimestamp": now, "updatedAtTimestamp": now}
        assert await graph.batch_upsert_nodes([
            {"_key": ids["a1"], "name": "Same", "createdBy": ids["owner"], **agent},
            {"_key": ids["a2"], "name": "Same", "createdBy": ids["owner"], **agent},                       # two agents, one name
            {"_key": ids["dead"], "name": "Dead", "isDeleted": True, "createdBy": ids["owner"], **agent},
            {"_key": ids["other"], "name": "Other server", "createdBy": ids["owner"], **agent},
            {"_key": ids["foreign"], "name": "Another org", "createdBy": ids["outsider"], **agent},
        ], AGENTS)
        server = {"name": "srv", "displayName": "Srv", "allTools": True, "userId": f"uid-{ids['owner']}", "createdBy": ids["owner"],
                  "createdAtTimestamp": now, "updatedAtTimestamp": now}
        assert await graph.batch_upsert_nodes([
            {"_key": ids["s1"], "instanceId": ids["instance"], **server},
            {"_key": ids["s2"], "instanceId": ids["instance"], **server},                                  # a1 attached twice
            {"_key": ids["s3"], "instanceId": ids["instance2"], **server},
            {"_key": ids["s4"], "instanceId": ids["instance"], **server},
        ], SERVERS)

        def edge(agent_key: str, server_key: str) -> dict:
            return {"from_id": ids[agent_key], "from_collection": AGENTS, "to_id": ids[server_key], "to_collection": SERVERS,
                    "createdAtTimestamp": now, "updatedAtTimestamp": now}
        assert await graph.batch_create_edges(
            [edge("a1", "s1"), edge("a2", "s1"), edge("a1", "s2"), edge("dead", "s1"), edge("other", "s3"), edge("foreign", "s4")], HAS_SERVER,
        )
        yield graph, ids


async def test_each_live_attached_agent_of_the_org_once_and_no_other_org(world: tuple[IGraphDBProvider, dict[str, str]]) -> None:
    graph, ids = world
    found = await graph.get_agents_using_mcp_instance(ids["instance"], ids["org"])
    assert sorted(found, key=lambda a: a["id"]) == sorted(
        [{"id": ids["a1"], "name": "Same"}, {"id": ids["a2"], "name": "Same"}], key=lambda a: a["id"],
    )
    assert await graph.get_agents_using_mcp_instance(ids["instance"], ids["org2"]) == [{"id": ids["foreign"], "name": "Another org"}]
    assert await graph.get_agents_using_mcp_instance(f"nope-{ids['instance']}", ids["org"]) == []
