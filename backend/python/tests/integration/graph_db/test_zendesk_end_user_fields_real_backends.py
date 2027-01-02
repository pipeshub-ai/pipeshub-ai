"""A Zendesk requester, granted READ on their ticket, reads none of the tags, agent-only status label, staff email,
submitting agent or agent group name Zendesk hides from them, once the connector re-reads a ticket stored before ticket
model 3; on Neo4j and ArangoDB.
The PostgreSQL run is ``postgres/test_zendesk_end_user_fields_pg.py``; the driver is ``zendesk_end_user_fields_support``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.zendesk_end_user_fields_support import (
    World,
    build_world,
    check_refresh_clears_an_outside_agents_person_edges,
    check_refresh_clears_what_zendesk_hides,
    check_refresh_stores_no_priority_where_zendesk_has_none,
    logger,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "zendesk_end_user_fields_it"


async def _remove(world: World) -> None:
    graph, user_ids = world.graph, [u["id"] for u in world.users.values()]
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.connectorId = $c OR n.id IN $ids OR n.orgId = $org DETACH DELETE n",
            parameters={"c": world.connector_id, "ids": [world.connector_id, world.org_id, *user_ids], "org": world.org_id},
        )
        return
    await graph.http_client.execute_aql(
        f"FOR d IN {CollectionNames.PEOPLE.value} FILTER d.orgId == @o REMOVE d IN {CollectionNames.PEOPLE.value}",
        {"o": world.org_id},
    )
    for collection in (CollectionNames.RECORDS.value, CollectionNames.TICKETS.value, CollectionNames.RECORD_GROUPS.value,
                       CollectionNames.GROUPS.value):
        await graph.http_client.execute_aql(
            f"FOR d IN {collection} FILTER d.connectorId == @c REMOVE d IN {collection}", {"c": world.connector_id}
        )
    for collection, keys in ((CollectionNames.USERS.value, user_ids), (CollectionNames.APPS.value, [world.connector_id]),
                             (CollectionNames.ORGS.value, [world.org_id])):
        await graph.http_client.execute_aql(
            f"FOR k IN @keys REMOVE k IN {collection} OPTIONS {{ignoreErrors: true}}", {"keys": keys}
        )


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                           else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        built = await build_world(graph, with_org_node=True)
        cleanup.push_async_callback(_remove, built)
        yield built


async def test_a_refreshed_ticket_holds_nothing_zendesk_hides_from_its_requester(world: World) -> None:
    await check_refresh_clears_what_zendesk_hides(world)


async def test_a_refresh_removes_an_outside_agents_person_edges(world: World) -> None:
    await check_refresh_clears_an_outside_agents_person_edges(world)


async def test_a_refresh_stores_no_priority_where_zendesk_has_none(world: World) -> None:
    await check_refresh_stores_no_priority_where_zendesk_has_none(world)
