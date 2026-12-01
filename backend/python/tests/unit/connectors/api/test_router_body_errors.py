"""A body the connectors router cannot read answers 400, a wrong-typed field 422, never 500 (API1-P6b).

Through the real router with a TestClient; collaborators are stubbed.
"""

import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.testclient import TestClient

from app.api.request_body import NOT_JSON, NOT_OBJECT
from app.connectors.api import router as r

BAD_JSON = b'{"connectorType": "jira",'
NOT_AN_OBJECT = b"[1]"
BAD_UTF8 = b'{"name": "\xff\xfe"}'


def _registry() -> MagicMock:
    registry = MagicMock()
    registry.get_connector_instance = AsyncMock(return_value=None)
    registry.get_active_agent_connector_instances = AsyncMock(return_value={"items": []})
    return registry


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def _session_user(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        anonymous = "x-anonymous" in request.headers
        request.state.user = {} if anonymous else {"userId": "u1", "orgId": "o1", "role": "admin"}
        return await call_next(request)

    container = MagicMock()
    container.logger = MagicMock(return_value=logging.getLogger("api1-p6b"))
    app.container = container
    app.state.connector_registry = _registry()
    app.state.graph_provider = AsyncMock()
    app.include_router(r.router)
    return TestClient(app, raise_server_exceptions=False)


def _send(client: TestClient, path: str, body: bytes, method: str = "POST") -> httpx.Response:
    return client.request(method, path, content=body, headers={"content-type": "application/json"})


# --- create -------------------------------------------------------------------------------------

@pytest.mark.parametrize("body,detail", [(BAD_JSON, NOT_JSON), (BAD_UTF8, NOT_JSON), (NOT_AN_OBJECT, NOT_OBJECT)])
def test_create_with_a_body_it_cannot_read_is_400(client, body, detail) -> None:
    resp = _send(client, "/api/v1/connectors/", body)
    assert (resp.status_code, resp.json()) == (400, {"detail": detail})


@pytest.mark.parametrize("field", ["instanceName", "scope"])
def test_create_with_a_text_field_of_another_type_is_422(client, field) -> None:
    body = {"connectorType": "jira", "instanceName": "Jira", "scope": "personal", field: 5}
    resp = _send(client, "/api/v1/connectors/", json.dumps(body).encode())
    assert (resp.status_code, resp.json()) == (422, {"detail": f"{field} must be text."})


# --- toggle -------------------------------------------------------------------------------------

def test_toggle_with_malformed_json_is_400(client) -> None:
    resp = _send(client, "/api/v1/connectors/c1/toggle", BAD_JSON)
    assert (resp.status_code, resp.json()) == (400, {"detail": NOT_JSON})


async def test_toggle_failing_before_its_body_is_read_answers_its_own_500() -> None:
    """The catch-all's log line reads toggle_type, which nothing has set yet."""
    request = MagicMock()
    request.app.container.logger.return_value = logging.getLogger("api1-p6b")
    request.state.user = {"userId": "u1", "orgId": "o1"}
    request.json = AsyncMock(side_effect=RuntimeError("client went away"))
    with pytest.raises(HTTPException) as e:
        await r.toggle_connector_instance("c1", request, graph_provider=AsyncMock())
    assert e.value.status_code == 500


# --- rename -------------------------------------------------------------------------------------

def test_rename_with_a_body_that_is_not_an_object_is_400(client) -> None:
    resp = _send(client, "/api/v1/connectors/c1/name", NOT_AN_OBJECT, method="PUT")
    assert (resp.status_code, resp.json()) == (400, {"detail": NOT_OBJECT})


def test_rename_with_a_name_of_another_type_is_422(client) -> None:
    resp = _send(client, "/api/v1/connectors/c1/name", b'{"instanceName": 5}', method="PUT")
    assert (resp.status_code, resp.json()) == (422, {"detail": "instanceName must be text."})


def test_rename_with_a_blank_name_keeps_its_400(client) -> None:
    resp = _send(client, "/api/v1/connectors/c1/name", b'{"instanceName": "  "}', method="PUT")
    assert (resp.status_code, resp.json()) == (400, {"detail": "instanceName is required"})


# --- the other routes that read a body --------------------------------------------------------

_BODY_ROUTES = [
    ("PUT", "/api/v1/connectors/c1/config/auth"),
    ("PUT", "/api/v1/connectors/c1/config/filters-sync"),
    ("POST", "/api/v1/connectors/c1/filters"),  # deprecated filters save
    ("POST", "/api/v1/connectors/registry/jira/test-connection"),
    ("POST", "/api/v1/oauth/jira"),  # OAuth app create
    ("PUT", "/api/v1/oauth/jira/oc1"),  # OAuth app update
]


@pytest.fixture
def body_client(client, monkeypatch) -> TestClient:
    """Each route gets as far as reading its body."""
    monkeypatch.setattr(r, "get_validated_connector_instance", AsyncMock(return_value={"type": "jira"}))
    monkeypatch.setattr(r, "check_beta_connector_access", AsyncMock())
    monkeypatch.setattr(r, "_connection_check_class", lambda _type: MagicMock())
    client.app.state.connector_registry.get_connector_metadata = AsyncMock(return_value={"scope": ["personal"]})
    return client


@pytest.mark.parametrize("method,path", _BODY_ROUTES)
@pytest.mark.parametrize("body,detail", [(BAD_JSON, NOT_JSON), (NOT_AN_OBJECT, NOT_OBJECT)])
def test_a_body_route_with_a_body_it_cannot_read_is_400(body_client, method, path, body, detail) -> None:
    resp = _send(body_client, path, body, method=method)
    assert (resp.status_code, resp.json()) == (400, {"detail": detail})


def test_oauth_app_create_with_a_name_of_another_type_is_422(body_client) -> None:
    resp = _send(body_client, "/api/v1/oauth/jira", b'{"oauthInstanceName": 5}')
    assert (resp.status_code, resp.json()) == (422, {"detail": "oauthInstanceName must be text."})


# --- reindex (the body is optional) -------------------------------------------------------------

def _reindex_request(json_error: Exception) -> MagicMock:
    request = MagicMock()
    request.app.container.logger.return_value = logging.getLogger("api1-p6b")
    request.app.state.connector_registry = _registry()
    request.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
    request.json = AsyncMock(side_effect=json_error)
    return request


_REINDEX_ROUTES = {
    "record": lambda request, graph: r.reindex_single_record("r1", request, graph_provider=graph, kafka_service=MagicMock()),
    "record group": lambda request, graph: r.reindex_record_group("rg1", request, graph_provider=graph, kafka_service=MagicMock()),
    "connector": lambda request, graph: r.reindex_connector("c1", request, kafka_service=MagicMock()),
}


@pytest.mark.parametrize("route", list(_REINDEX_ROUTES))
@pytest.mark.parametrize("doc", ["{bad", '{"depth": '])
async def test_reindex_with_a_malformed_body_is_400_not_a_reindex_with_defaults(route, doc) -> None:
    request = _reindex_request(json.JSONDecodeError("Expecting value", doc, 0))
    graph = AsyncMock()
    with pytest.raises(HTTPException) as e:
        await _REINDEX_ROUTES[route](request, graph)
    assert (e.value.status_code, e.value.detail) == (400, NOT_JSON)
    assert graph.mock_calls == []
    request.app.state.connector_registry.get_connector_instance.assert_not_awaited()


@pytest.mark.parametrize("route", list(_REINDEX_ROUTES))
async def test_reindex_with_a_body_that_is_not_an_object_is_400(route) -> None:
    request = _reindex_request(None)
    request.json = AsyncMock(return_value=[1])
    with pytest.raises(HTTPException) as e:
        await _REINDEX_ROUTES[route](request, AsyncMock())
    assert (e.value.status_code, e.value.detail) == (400, NOT_OBJECT)


@pytest.mark.parametrize("route", list(_REINDEX_ROUTES))
@pytest.mark.parametrize("doc", ["", "  \n"])
async def test_reindex_with_an_empty_body_goes_on_without_one(route, doc) -> None:
    request = _reindex_request(json.JSONDecodeError("Expecting value", doc, 0))
    graph = AsyncMock()
    with contextlib.suppress(HTTPException):  # what the stubs answer past the body is not this test's concern
        await _REINDEX_ROUTES[route](request, graph)
    went_on = graph.mock_calls or request.app.state.connector_registry.get_connector_instance.await_count
    assert went_on, "the route stopped at its empty body"


@pytest.mark.parametrize("depth", ["abc", True, 1.5, None, [1]])
def test_reindex_depth_that_is_not_a_whole_number_is_422(depth) -> None:
    with pytest.raises(HTTPException) as e:
        r._parse_reindex_body({"depth": depth})
    assert (e.value.status_code, e.value.detail) == (422, "depth must be a whole number.")


@pytest.mark.parametrize("body,expected", [(None, (0, None)), ({}, (0, None)), ({"depth": -1}, (-1, None)), ({"depth": 2}, (2, None))])
def test_reindex_depth_that_is_a_whole_number_or_absent_is_kept(body, expected) -> None:
    assert r._parse_reindex_body(body) == expected


# --- active agent instances ---------------------------------------------------------------------

def test_active_agents_with_an_unknown_scope_keeps_its_400(client) -> None:
    resp = client.get("/api/v1/connectors/agents/active?scope=bogus")
    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("Invalid scope.")


def test_active_agents_without_a_user_keeps_its_401(client) -> None:
    resp = client.get("/api/v1/connectors/agents/active", headers={"x-anonymous": "1"})
    assert (resp.status_code, resp.json()) == (401, {"detail": "User not authenticated"})


def test_active_agents_with_a_known_scope_is_200(client) -> None:
    assert client.get("/api/v1/connectors/agents/active?scope=team").status_code == 200
