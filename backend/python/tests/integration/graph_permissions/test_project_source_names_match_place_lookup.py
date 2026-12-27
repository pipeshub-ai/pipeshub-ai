"""A project names a source to a member only when that member can open it, and the two checks that decide it agree.

A project's answer carries the names of its sources. Node sends a source's name only when the caller can open it,
by one batched ``check_access`` call for every source of the answer (``readable_for_reader``, behind
``POST /api/v1/chat/records/access``). The chat page later looks each source up one by one
(``GET /knowledge-hub/nodes/<type>/<id>?include=breadcrumbs&limit=1``) and shows "A source you can't open" on a 404.
If the two disagreed, a member would see a name and then "can't open" (a leak), or a source they can open with no
name. This checks, on a real store, that they agree for every kind of project source: an app, a collection, a
record group, a folder and a record, granted to the user, to a team or group they are in, to the whole org, through
a role, or not at all, including a group granted in a connector the user cannot reach.

Neo4j only (the workspace runs the other stores in CI; Arango and PostgreSQL decide both from the same
``check_access`` and ``admitted`` flag).
"""

import logging
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.routes.chatbot import readable_for_reader
from app.connectors.sources.localKB.api import knowledge_hub_router as router_module
from app.connectors.sources.localKB.api.knowledge_hub_router import (
    get_knowledge_hub_service,
    knowledge_hub_router,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)

from .fixture_graph import ORG, USER_U
from .loaders import load_into_neo4j
from .test_provider_v2_search import production_shaped

pytestmark = pytest.mark.integration

USER_ID = "user-u-id"

#: (the type the place lookup asks with, node id, whether user U can open it, how).
SOURCES = [
    ("app", "kb-1", True, "a collection shared with the user"),
    ("app", "kb-2", False, "a collection shared with someone else"),
    ("recordGroup", "pl-rg1", True, "a record group the user reaches"),
    ("recordGroup", "pl-rg4", True, "a record group granted to the user"),
    ("recordGroup", "pl-rg2", False, "a record group with no grant, holding granted records"),
    ("recordGroup", "gate-rg1", False, "a record group granted in a connector the user cannot reach"),
    ("folder", "kb-f2", True, "a folder in an open collection"),
    ("folder", "pl-r3", False, "a folder with no grant, holding a granted record"),
    ("record", "ex1-r4", False, "a restricted record"),
    ("record", "gp-user", True, "a record granted to the user"),
    ("record", "gp-group", True, "a record granted to a group the user is in"),
    ("record", "gp-role", True, "a record granted to a role the user holds"),
    ("record", "gp-team", True, "a record granted to a team the user is in"),
    ("record", "gp-org", True, "a record granted to the whole org"),
    ("record", "gp-other-org", False, "a record in a group the user cannot open, granted to nobody"),
]


class _SigningConfig:
    async def get_config(self, key: str, *args: object, **kwargs: object) -> dict:
        return {"scopedJwtSecret": "test-only-cursor-key"}


@pytest.fixture(scope="module")
async def graph(neo4j_provider, neo4j_settings) -> dict:
    nodes, edges = production_shaped()
    by_id = {n["id"]: n for n in nodes}
    by_id[USER_U]["props"]["userId"] = USER_ID
    await load_into_neo4j(neo4j_settings, nodes, edges)
    return {n["id"]: n["props"].get("recordName") or n["props"].get("groupName") or n["props"].get("name") or "" for n in nodes}


@pytest.fixture
async def client(graph, neo4j_provider, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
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


async def _place_lookup_opens(client: httpx.AsyncClient, node_type: str, node_id: str) -> bool:
    """The chat page's lookup: 200 places the source, 404 is "A source you can't open"."""
    response = await client.get(
        f"/api/v1/knowledge-hub/nodes/{node_type}/{node_id}", params={"include": "breadcrumbs", "limit": 1},
    )
    assert response.status_code in (200, 404), (node_id, response.status_code, response.text)
    return response.status_code == 200


async def test_the_project_answer_names_exactly_the_sources_the_place_lookup_opens(client, graph, neo4j_provider) -> None:
    ids = {node_id for _, node_id, _, _ in SOURCES}
    # One call for every source, as the project answer makes it.
    named = await readable_for_reader(neo4j_provider, ids, USER_ID, ORG)
    for node_type, node_id, opens, how in SOURCES:
        lookup = await _place_lookup_opens(client, node_type, node_id)
        assert lookup is opens, (how, node_id, "place lookup")
        assert (node_id in named) is opens, (how, node_id, "batch check")
    # A name is sent only for one that opens, and it is the source's own.
    assert set(named) == {node_id for _, node_id, opens, _ in SOURCES if opens}
    for node_id, name in named.items():
        assert name == graph[node_id], node_id


async def test_someone_else_is_answered_for_themself(client, neo4j_provider) -> None:
    """The check is the caller's: a user the graph does not know gets no name at all."""
    ids = {node_id for _, node_id, _, _ in SOURCES}
    assert await readable_for_reader(neo4j_provider, ids, "no-such-user", ORG) == {}
    assert await readable_for_reader(neo4j_provider, ids, USER_ID, "another-org") == {}
