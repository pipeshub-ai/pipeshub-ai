"""A signed-in caller whose graph user is missing, malformed or has no email is not a 401.

Node has already verified the bearer when these routes run. A 401 from them tells the web app (and any OAuth or MCP
client) that the session or token is bad: the app refreshes the token for nothing and replays the request, and an OAuth
client may drop its token. The answers: no such user 404 (as skills.py, agent.py and entity.py answer), a user record
without a key 500 (our data is broken), and, for per-user connectors, a user without an email 403 (they cannot use
the feature). A request with no userId keeps its 401.

Every request goes through the real routers (toolsets, mcp_servers, user_access_router) behind the real request-log
middleware and an auth stand-in that binds the org as authMiddleware does. Only the graph and the config store are fakes.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from dependency_injector import providers
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.middlewares.request_log import install_request_logging
from app.api.routes import mcp_servers
from app.api.routes import toolsets as toolset_routes
from app.connectors.api import user_access_router as ua
from app.edition_containers import ConnectorAppContainer
from app.utils import user_lookup
from app.utils.user_messages import action_failed
from tests.support.bound_org import bound_like_auth
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.api.routes.test_toolsets_configured_route import _Registry

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG, USER, AGENT, CONNECTOR = "org-1", "user-1", "agent-1", "notion-1"
# Pinned literally, so a reword of the 403 sentence shows up as a test change.
NO_EMAIL = "Your account has no email address, and per-user connectors need one. Ask your admin to add it."
NORMAL_USER = {"_key": "uk-1", "userId": USER, "orgId": ORG, "email": "ann@acme.com"}
NOTION_APP = {"_key": CONNECTOR, "type": ua.NOTION_CONNECTOR_TYPE, "scope": "team", "orgId": ORG, "name": "Notion"}
PER_USER_CONFIG = {"sync": {"accessMode": "per_user"}, "auth": {}}
NO_USER_ID = {"x-no-user-id": "1"}


class FakeGraph:
    """The provider calls these routes make. ``user`` is the caller's graph record (None: there is none);
    ``down`` makes the user read fail as a store outage does with ``raise_on_error``."""

    def __init__(self, user: dict[str, Any] | None) -> None:
        self.user, self.down, self.permission_checked_for = user, False, None

    async def get_user_by_user_id(self, user_id: str | None, *, raise_on_error: bool = False, **_: Any) -> Any:  # noqa: ANN401
        if self.down:
            raise ConnectionError("graph down")
        return copy.deepcopy(self.user) if user_id == USER else None

    async def check_agent_permission(
        self, agent_key: str, user_key: str, org_id: str, *, raise_on_error: bool = False, **_: Any  # noqa: ANN401
    ) -> dict[str, Any] | None:
        self.permission_checked_for = user_key
        return {"can_edit": True, "can_view": True} if agent_key == AGENT and org_id == ORG else None

    async def get_agent(
        self, agent_key: str, org_id: str, *, raise_on_error: bool = False, **_: Any  # noqa: ANN401
    ) -> dict[str, Any] | None:
        return {"_key": AGENT, "isServiceAccount": True} if agent_key == AGENT else None

    async def get_document(self, key: str, collection: str, raise_on_error: bool = False, **_: Any) -> Any:  # noqa: ANN401
        return copy.deepcopy(NOTION_APP) if key == CONNECTOR else None

    async def get_filtered_connector_instances(self, **_: Any) -> tuple[list[dict[str, Any]], int]:  # noqa: ANN401
        return [], 0


@pytest.fixture(autouse=True)
def no_user_node_ensurer() -> Iterator[None]:
    # Only the connectors service registers one (connectors_main); unset, a missing user stays missing.
    with patch.dict(user_lookup._ensurer, clear=True):
        yield


@pytest.fixture
def config() -> InMemoryConfigService:
    service = InMemoryConfigService()
    service.values[f"/services/connectors/{CONNECTOR}/config"] = PER_USER_CONFIG
    return service


def _client(app: FastAPI, graph: FakeGraph) -> TestClient:
    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any) -> Any:  # noqa: ANN401
        request.state.user = {"orgId": ORG} if "x-no-user-id" in request.headers else {"userId": USER, "orgId": ORG}
        with bound_like_auth(request.state.user):
            return await call_next(request)

    install_request_logging(app)
    app.state.graph_provider = graph
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def toolsets_client(config: InMemoryConfigService) -> Iterator[Any]:
    container = ConnectorAppContainer()
    container.config_service.override(providers.Object(config))
    container.wire(modules=[toolset_routes])

    def make(graph: FakeGraph) -> TestClient:
        app = FastAPI()
        app.state.toolset_registry = _Registry()
        app.include_router(toolset_routes.router)
        return _client(app, graph)

    try:
        yield make
    finally:
        container.unwire()


@pytest.fixture
def mcp_client(config: InMemoryConfigService) -> Iterator[Any]:
    def make(graph: FakeGraph) -> TestClient:
        app = FastAPI()
        app.include_router(mcp_servers.router)
        app.state.config_service = config
        return _client(app, graph)

    with patch("app.agents.mcp.service.is_mcp_enabled", new=AsyncMock(return_value=True)):
        yield make


@pytest.fixture
def user_access_client(config: InMemoryConfigService) -> Any:  # noqa: ANN401
    def make(graph: FakeGraph) -> TestClient:
        app = FastAPI()
        app.include_router(ua.user_access_router)
        app.container = SimpleNamespace(config_service=lambda: config)
        app.state.connector_registry = SimpleNamespace(belongs_to_org=AsyncMock(return_value=True))
        return _client(app, graph)

    return make


AGENT_GET = f"/api/v1/toolsets/agents/{AGENT}"
AGENT_WRITE = f"/api/v1/toolsets/agents/{AGENT}/instances/i1/authenticate"
MCP_AGENT_GET = f"/api/v1/mcp-servers/agents/{AGENT}"
MINE = "/api/v1/connectors/user-access/mine"
MY_CONNECTION = f"/api/v1/connectors/{CONNECTOR}/user-access"


# ---- the agent toolsets routes (_resolve_agent_with_permission), shared by the MCP agent routes

def test_agent_toolsets_for_a_user_with_no_graph_record_is_404(toolsets_client: Any) -> None:  # noqa: ANN401
    response = toolsets_client(FakeGraph(None)).get(AGENT_GET)
    assert (response.status_code, response.json()["detail"]) == (404, "User not found."), response.text


def test_agent_toolset_write_for_a_user_with_no_graph_record_is_404(toolsets_client: Any) -> None:  # noqa: ANN401
    response = toolsets_client(FakeGraph(None)).post(AGENT_WRITE, json={"auth": {"apiToken": "x"}})
    assert response.status_code == 404, response.text


def test_agent_mcp_servers_for_a_user_with_no_graph_record_is_404(mcp_client: Any) -> None:  # noqa: ANN401
    response = mcp_client(FakeGraph(None)).get(MCP_AGENT_GET)
    assert response.status_code == 404, response.text


def test_agent_toolsets_for_a_user_record_with_no_key_is_500(toolsets_client: Any) -> None:  # noqa: ANN401
    response = toolsets_client(FakeGraph({"userId": USER, "email": "ann@acme.com"})).get(AGENT_GET)
    assert (response.status_code, response.json()["detail"]) == (
        500, action_failed("check your access to this agent"),
    ), response.text


# unchanged answers

def test_agent_toolsets_without_a_user_id_keeps_its_401(toolsets_client: Any) -> None:  # noqa: ANN401
    assert toolsets_client(FakeGraph(NORMAL_USER)).get(AGENT_GET, headers=NO_USER_ID).status_code == 401


def test_agent_toolsets_for_a_normal_user_is_200_and_checks_their_key(toolsets_client: Any) -> None:  # noqa: ANN401
    graph = FakeGraph(NORMAL_USER)
    response = toolsets_client(graph).get(AGENT_GET)
    assert response.status_code == 200, response.text
    assert graph.permission_checked_for == "uk-1"


def test_agent_toolsets_for_a_user_record_keyed_by_id_is_200(toolsets_client: Any) -> None:  # noqa: ANN401
    graph = FakeGraph({"id": "uk-2", "userId": USER, "email": "ann@acme.com"})
    assert toolsets_client(graph).get(AGENT_GET).status_code == 200
    assert graph.permission_checked_for == "uk-2"


def test_agent_toolsets_with_the_graph_down_keeps_its_503(toolsets_client: Any) -> None:  # noqa: ANN401
    graph = FakeGraph(NORMAL_USER)
    graph.down = True
    response = toolsets_client(graph).get(AGENT_GET)
    assert (response.status_code, response.headers.get("retry-after")) == (503, "5"), response.text


# ---- the per-user connector routes (user_access_router._caller)

@pytest.mark.parametrize("path", [MINE, MY_CONNECTION])
def test_per_user_access_for_a_user_with_no_graph_record_is_404(user_access_client: Any, path: str) -> None:  # noqa: ANN401
    response = user_access_client(FakeGraph(None)).get(path)
    assert (response.status_code, response.json()["detail"]) == (404, "User not found."), response.text


@pytest.mark.parametrize("method, path", [("get", MINE), ("get", MY_CONNECTION), ("post", MY_CONNECTION)])
def test_per_user_access_for_a_user_without_an_email_is_403(user_access_client: Any, method: str, path: str) -> None:  # noqa: ANN401
    client = user_access_client(FakeGraph({"_key": "uk-1", "userId": USER, "orgId": ORG}))
    response = client.request(method, path, json={"token": "tok"} if method == "post" else None)
    assert (response.status_code, response.json()["detail"]) == (403, NO_EMAIL), response.text


@pytest.mark.parametrize("user", [{"userId": USER, "email": "ann@acme.com"}, {"userId": USER}])
def test_per_user_access_for_a_user_record_with_no_key_is_500(
    user_access_client: Any, user: dict[str, Any]  # noqa: ANN401
) -> None:
    # With no email either, the broken record wins over the 403.
    response = user_access_client(FakeGraph(user)).get(MINE)
    assert (response.status_code, response.json()["detail"]) == (500, action_failed("check your access")), response.text


# unchanged answers

@pytest.mark.parametrize("path", [MINE, MY_CONNECTION])
def test_per_user_access_without_a_user_id_keeps_its_401(user_access_client: Any, path: str) -> None:  # noqa: ANN401
    response = user_access_client(FakeGraph(NORMAL_USER)).get(path, headers=NO_USER_ID)
    assert (response.status_code, response.json()["detail"]) == (401, "Authentication required"), response.text


@pytest.mark.parametrize("user", [NORMAL_USER, {"id": "uk-2", "userId": USER, "orgId": ORG, "email": "ann@acme.com"}])
def test_per_user_access_for_a_normal_user_is_unchanged(user_access_client: Any, user: dict[str, Any]) -> None:  # noqa: ANN401
    client = user_access_client(FakeGraph(user))
    mine, mine_connection = client.get(MINE), client.get(MY_CONNECTION)
    assert (mine.status_code, mine.json()) == (200, {"connectors": []}), mine.text
    assert mine_connection.status_code == 200, mine_connection.text
    assert mine_connection.json()["connected"] is False


def test_per_user_access_with_the_graph_down_keeps_its_503(user_access_client: Any) -> None:  # noqa: ANN401
    graph = FakeGraph(NORMAL_USER)
    graph.down = True
    response = user_access_client(graph).get(MINE)
    assert (response.status_code, response.headers.get("retry-after")) == (503, "5"), response.text
