"""GitLab's check of stored confidential issues, on a real Neo4j and a real ArangoDB.

Each run gives a stored confidential issue the author and assignee grants the project's members allow: a member who
left loses theirs, and one who may now read it gains one. The issue's stored grants are read back from the store, so
the edge shape each store returns must name its principal, and the write must change nothing but the direct grants.
A grant the check cannot name (the organization's) is never removed; the missing ones are only added, and the grant of a member who left is removed on its own.

The connector's own permission code and the production processor write to the store; only the member listing is
given. The PostgreSQL cases are in ``postgres/test_gitlab_confidential_rejudge.py``.

Runs on Neo4j and ArangoDB (backend-matrix). Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL,
ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.arango.arango_http_provider import EDGE_COLLECTIONS
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.gitlab_rejudge_support import (
    Rejudge,
    World,
    seed_world,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "gitlab_confidential_rejudge_it"
logger = logging.getLogger("gitlab-confidential-rejudge-it")


async def _remove(graph, world: World) -> None:
    ids = world.node_ids()
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.connectorId = $c OR n.id IN $ids DETACH DELETE n",
            parameters={"c": world.connector_id, "ids": ids},
        )
        return
    # By handle: a ticket's subtype document carries no connectorId, and the write adds edges of several kinds.
    keys = {
        collection: await graph.http_client.execute_aql(
            f"FOR d IN {collection} FILTER d.connectorId == @c RETURN d._key", {"c": world.connector_id},
        )
        for collection in ("records", "recordGroups", "groups")
    } | {"users": world.user_keys(), "apps": [world.connector_id], "organizations": [world.org_id]}
    keys["tickets"] = keys["records"]
    handles = [f"{collection}/{key}" for collection, ks in keys.items() for key in ks]
    for edge, _ in EDGE_COLLECTIONS:
        await graph.http_client.execute_aql(
            f"FOR e IN {edge} FILTER e._from IN @h OR e._to IN @h REMOVE e IN {edge}", {"h": handles},
        )
    for collection, ks in keys.items():
        await graph.http_client.execute_aql(
            f"FOR k IN @keys REMOVE k IN {collection} OPTIONS {{ignoreErrors: true}}", {"keys": ks},
        )


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        worlds: list[World] = []

        async def make(**kw) -> tuple[World, Rejudge]:
            world = World(run=uuid.uuid4().hex[:10], **kw)
            worlds.append(world)
            cleanup.push_async_callback(_remove, graph, world)
            return world, await seed_world(graph, world, logger)

        yield make


async def test_a_member_who_left_loses_their_grant_and_one_who_may_read_gains_one(store) -> None:
    world, check = await store()
    assert await check.grants() == {(check.user("bob"), "OWNER"), (check.user("carol"), "OWNER")}
    inherit = await check.edges_from_issue("inheritPermissions")
    belongs = await check.edges_from_issue("belongsTo")
    assert inherit, "the issue inherits its confidential group's access"

    await check.run(["bob", "erin"])  # carol left the project

    assert await check.grants() == {(check.user("bob"), "OWNER"), (check.user("erin"), "OWNER")}
    assert await check.edges_from_issue("inheritPermissions") == inherit, "only the direct grants change"
    assert await check.edges_from_issue("belongsTo") == belongs
    assert check.problems == []

    await check.run(["bob", "erin"])
    assert await check.grants() == {(check.user("bob"), "OWNER"), (check.user("erin"), "OWNER")}


async def test_a_grant_the_check_cannot_name_is_kept_and_the_missing_ones_added(store) -> None:
    world, check = await store(org_grant=True)
    org = (f"organizations/{world.org_id}", "READER")
    before = await check.grants()
    assert org in before or (f"organizations/{world.org_id}", "READ") in before

    await check.run(["bob", "erin"])  # carol left, erin may read it

    after = await check.grants()
    assert before - after == {(check.user("carol"), "OWNER")}, "only the member who left loses a grant"
    assert (check.user("erin"), "OWNER") in after
    assert any("kept their access" in p for p in check.problems)

    await check.run(["bob", "erin"])
    assert await check.grants() == after, "the next run changes nothing"


async def test_a_user_whose_node_names_no_org_keeps_their_grant(store) -> None:
    world, check = await store(bob_without_org=True)
    assert (check.user("bob"), "OWNER") in await check.grants()

    await check.run(["bob", "carol"])

    assert (check.user("bob"), "OWNER") in await check.grants()


async def test_a_leaver_beside_a_user_whose_node_names_no_org_loses_their_grant(store) -> None:
    world, check = await store(bob_without_org=True)

    await check.run(["bob"])  # carol left the project

    after = await check.grants()
    assert (check.user("bob"), "OWNER") in after
    assert (check.user("carol"), "OWNER") not in after
