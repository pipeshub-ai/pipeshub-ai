"""A search under a node the user cannot open answers like a node that does not exist, whatever it holds.

The @ menu of a project chat searches under each of the project's sources (``GET /knowledge-hub/nodes/<type>/<id>?q=...``)
before it knows whether this member may open every one of them, and relies on this route to answer nothing for one they
cannot. Each case below names a record group, a folder, a record and a collection the user cannot open, each holding
something the search text matches (some of it readable to the user by another path), and checks the real route on a
real store: a 404 with the same body as for an id that exists nowhere, for any search text, browse or flattened, and no
row, name or id from inside. A node the user can open, with the same search text, finds what it holds, so the refusal
is not an empty search. A cursor taken from an openable node's first page and sent after the user's access to that
node is gone gets the same 404: admission is decided again on every page, not only the first.

Neo4j only (Arango and PostgreSQL decide the same ``admitted`` flag in their own ``get_knowledge_hub_connector_page_v3``).
"""

import logging
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI, Request
from neo4j import AsyncGraphDatabase

from app.connectors.sources.localKB.api import knowledge_hub_router as router_module
from app.connectors.sources.localKB.api.knowledge_hub_router import (
    get_knowledge_hub_service,
    knowledge_hub_router,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)

from .fixture_graph import ORG, TS, USER_U
from .loaders import load_into_neo4j
from .test_provider_v2_search import production_shaped

pytestmark = pytest.mark.integration

USER_ID = "user-u-id"
NOT_FOUND = {"detail": "Node not found"}

#: (parent type as the menu sends it, node id, text that matches something inside it, what is inside it)
REFUSED = [
    # A group the user holds no grant on; inside it are records and a group they are granted.
    ("recordGroup", "pl-rg2", "Granted", {"pl-r9", "pl-rg4", "pl-r14", "pl-f5", "pl-r15"}),
    # A group the user is granted, in a connector they cannot reach.
    ("recordGroup", "gate-rg1", "gated", {"gate-r3"}),
    # A folder with no grant and no inheritance; a record below it is granted.
    ("folder", "pl-r3", "Granted", {"pl-r6", "pl-r13"}),
    # The same node asked as a record, and a restricted page with a page below it.
    ("record", "pl-r3", "Granted", {"pl-r6", "pl-r13"}),
    ("record", "ex1-r4", "Page", {"ex1-r6"}),
    # A collection shared with someone else.
    ("app", "kb-2", "Unreachable", {"kb2-r1"}),
]

#: The same search under a node the user can open finds what it holds.
OPEN = [
    ("recordGroup", "pl-rg1", "Reachable", {"pl-r5"}),
    ("recordGroup", "pl-rg4", "Granted", {"pl-r14"}),
    ("folder", "kb-f2", "Doc", {"kb-r3"}),
    ("record", "kb-f2", "Doc", {"kb-r3"}),
    ("app", "kb-1", "Doc", {"kb-r3", "kb-r4"}),
]


#: (parent type, node id, text with at least two matches inside or None to list without one, the edge that opens it for
#: the user, edge properties). The cursor of a one-row first page is sent again after that edge is deleted.
REVOKED = [
    # A group the user opens through their own grant.
    ("recordGroup", "dec-rg2", "item", "PERMISSION", "dec-rg2", {"type": "USER", "role": "READER", "createdAtTimestamp": TS}),
    # The same group, when the user's relation to its connector goes.
    ("recordGroup", "dec-rg2", "item", "USER_APP_RELATION", "dec-rgl-app", {"syncState": "COMPLETED", "lastSyncUpdate": TS}),
    # A folder in a collection, listed without a text, when the collection's grant goes.
    ("folder", "kb-f1", None, "PERMISSION", "kb-1", {"type": "USER", "role": "WRITER", "createdAtTimestamp": TS}),
    # The collection itself.
    ("app", "kb-1", "Doc", "PERMISSION", "kb-1", {"type": "USER", "role": "WRITER", "createdAtTimestamp": TS}),
]


class _SigningConfig:
    """Gives the service a cursor-signing key, as a real install does, so first pages carry a cursor."""

    async def get_config(self, key: str, *args: object, **kwargs: object) -> dict:
        return {"scopedJwtSecret": "test-only-cursor-key"}


@pytest.fixture(scope="module")
async def graph(neo4j_provider, neo4j_settings) -> dict:
    nodes, edges = production_shaped()
    by_id = {n["id"]: n for n in nodes}
    # The route finds the caller's graph user by the token's userId.
    by_id[USER_U]["props"]["userId"] = USER_ID
    await load_into_neo4j(neo4j_settings, nodes, edges)
    names = {
        n["id"]: n["props"].get("recordName") or n["props"].get("groupName") or n["props"].get("name") or ""
        for n in nodes
    }
    return {"names": names}


@pytest.fixture
async def client(graph, neo4j_provider, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    # The harness's ids are not UUIDs; the route's format check is not an access check.
    monkeypatch.setattr(router_module, "_validate_uuid_format", lambda value, field_name: None)
    app = FastAPI()
    app.include_router(knowledge_hub_router)
    app.state.graph_provider = neo4j_provider
    service = KnowledgeHubService(logging.getLogger(__name__), neo4j_provider, config_service=_SigningConfig(), excluded_app_ids=frozenset())
    app.dependency_overrides[get_knowledge_hub_service] = lambda: service

    @app.middleware("http")
    async def signed_in(request: Request, call_next):  # noqa: ANN202 - Starlette's middleware signature
        request.state.user = {"userId": USER_ID, "orgId": ORG, "role": "member"}
        return await call_next(request)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://kh") as http:
        yield http


async def _search(client: httpx.AsyncClient, parent_type: str, node_id: str, q: str, *, flattened: bool = True) -> httpx.Response:
    """The request the menu's search makes, as Node forwards it."""
    return await client.get(
        f"/api/v1/knowledge-hub/nodes/{parent_type}/{node_id}",
        params={"q": q, "flattened": str(flattened).lower(), "only_containers": "false", "limit": 20, "sort_by": "name", "sort_order": "asc"},
    )


async def _next_page(client: httpx.AsyncClient, parent_type: str, node_id: str, cursor: str) -> httpx.Response:
    return await client.get(f"/api/v1/knowledge-hub/nodes/{parent_type}/{node_id}", params={"cursor": cursor, "limit": 1})


async def _write(settings: dict, query: str, **params: object) -> int:
    """Runs one Cypher write; returns how many relationships it created or deleted."""
    driver = AsyncGraphDatabase.driver(settings["uri"], auth=(settings["username"], settings["password"]))
    try:
        async with driver.session(database=settings["database"]) as session:
            counters = (await (await session.run(query, **params)).consume()).counters
            return counters.relationships_deleted + counters.relationships_created
    finally:
        await driver.close()


async def _root_search(client: httpx.AsyncClient, q: str) -> set[str]:
    response = await client.get(
        "/api/v1/knowledge-hub/nodes",
        params={"q": q, "flattened": "true", "only_containers": "false", "limit": 200, "sort_by": "name", "sort_order": "asc"},
    )
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()["items"]}


@pytest.mark.parametrize(("parent_type", "node_id", "q", "expected"), OPEN, ids=[f"{t}:{i}" for t, i, _, _ in OPEN])
async def test_a_search_under_a_node_the_user_can_open_finds_what_it_holds(client, parent_type, node_id, q, expected) -> None:
    response = await _search(client, parent_type, node_id, q)
    assert response.status_code == 200, response.text
    found = {item["id"] for item in response.json()["items"]}
    assert expected <= found, (node_id, sorted(found))


@pytest.mark.parametrize(("parent_type", "node_id", "q", "inside"), REFUSED, ids=[f"{t}:{i}" for t, i, _, _ in REFUSED])
async def test_a_search_under_a_node_the_user_cannot_open_answers_as_for_no_node(client, graph, parent_type, node_id, q, inside) -> None:
    # The user cannot open the node itself: it is not found by its own name.
    assert node_id not in await _root_search(client, graph["names"][node_id][:40])
    nowhere = await _search(client, parent_type, "no-such-node", q)
    assert (nowhere.status_code, nowhere.json()) == (404, NOT_FOUND)
    secrets = inside | {node_id}
    secret_names = {graph["names"][i] for i in secrets if graph["names"][i]}
    for text in (q, "zzqx-nothing-matches"):
        for flattened in (True, False):
            response = await _search(client, parent_type, node_id, text, flattened=flattened)
            # The same answer as for an id that exists nowhere: neither the node, its type nor what it holds shows.
            assert (response.status_code, response.json()) == (404, NOT_FOUND), (node_id, text, flattened, response.text)
            assert dict(response.headers) == dict(nowhere.headers) | {"content-length": response.headers["content-length"]}
            body = response.text
            assert not [s for s in secrets | secret_names if s and s in body], body


async def test_what_the_refused_nodes_hold_is_readable_by_another_path_for_some(client) -> None:
    """The refusal is the parent's, not an empty search: granted records inside a refused group are found from
    the top, yet the search under their parent (pl-rg2) shows none of them."""
    found = await _root_search(client, "Granted")
    assert {"pl-r9", "pl-r14", "pl-r15"} <= found, sorted(found)


@pytest.mark.parametrize(
    ("parent_type", "node_id", "q", "edge", "edge_to", "edge_props"),
    REVOKED,
    ids=[f"{t}:{i}:{e}" for t, i, _, e, _, _ in REVOKED],
)
async def test_a_cursor_sent_after_access_to_its_parent_is_gone_answers_as_for_no_node(
    client, graph, neo4j_settings, parent_type, node_id, q, edge, edge_to, edge_props
) -> None:
    """The menu keeps a source's place and its next-page cursor; once the user can no longer open that source, the
    cursor's page is the same 404 as an id that exists nowhere, with no row."""
    params = {"flattened": "true", "only_containers": "false", "limit": 1, "sort_by": "name", "sort_order": "asc"}
    first = await client.get(f"/api/v1/knowledge-hub/nodes/{parent_type}/{node_id}", params=params | ({"q": q} if q else {}))
    assert first.status_code == 200 and len(first.json()["items"]) == 1, first.text
    cursor = first.json()["pagination"].get("nextCursor")
    assert cursor, "the first page must carry a cursor (the service signs them)"
    # While the user can open the node, the cursor pages on.
    second = await _next_page(client, parent_type, node_id, cursor)
    assert second.status_code == 200 and second.json()["items"], second.text
    secrets = {item["id"] for item in first.json()["items"] + second.json()["items"]} | {node_id}

    nowhere = await _search(client, parent_type, "no-such-node", q or "Doc")
    removed = await _write(neo4j_settings, f"MATCH (:User {{id:$u}})-[r:{edge}]->({{id:$n}}) DELETE r", u=USER_U, n=edge_to)
    assert removed == 1
    try:
        response = await _next_page(client, parent_type, node_id, cursor)
        assert (response.status_code, response.json()) == (404, NOT_FOUND), (node_id, edge, response.status_code, response.text)
        assert dict(response.headers) == dict(nowhere.headers) | {"content-length": response.headers["content-length"]}
        assert not [s for s in secrets if s in response.text], response.text
    finally:
        restored = await _write(
            neo4j_settings, f"MATCH (u:User {{id:$u}}), (n {{id:$n}}) CREATE (u)-[r:{edge}]->(n) SET r = $props", u=USER_U, n=edge_to, props=edge_props
        )
        assert restored == 1
    assert (await _next_page(client, parent_type, node_id, cursor)).status_code == 200
