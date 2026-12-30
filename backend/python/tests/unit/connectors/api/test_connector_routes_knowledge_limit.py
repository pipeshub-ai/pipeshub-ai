"""A token's knowledge limit applies to every route that takes a connector or collection id.

Each mounted route with a ``connector_id`` is called over HTTP, with its own dependencies, by a token limited to one
collection: another collection of the same owner answers exactly as an id nobody has, before the graph, the registry or
the broker is asked anything. The routes come from the mounted routers, so a new one without the check fails here.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

import app.edition_config  # noqa: F401 - the routers load cleanly only after this
from app.api.connection_limit import (
    CANNOT_ADD_SOURCE_MESSAGE,
    page_inside_connection,
    refuse_any_connection_limit,
)
from app.api.middlewares.auth import (
    SESSION_ONLY_DETAIL,
    AuthTokenType,
    require_interactive_session,
)
from app.config.constants.service import OAuthScopes
from app.connectors.api import router as routes
from app.connectors.api import user_access_router
from app.connectors.api.permission_explain_router import permission_explain_router
from app.connectors.sources.localKB.api.kb_router import (
    get_kb_service,
    list_user_knowledge_bases,
)
from app.core.org_context import OrgContext, bind
from app.utils.user_messages import not_found
from tests.unit.api.test_connection_limit_routes import ROWS as GRAPH_ROWS
from tests.unit.api.test_connection_limit_routes import _graph
from tests.unit.api.test_route_auth_policy import _mounted_routes

if TYPE_CHECKING:
    from fastapi.dependencies.models import Dependant
    from fastapi.routing import APIRoute

MINE, OTHER, MADE_UP = "kb-mine", "kb-other", "kb-made-up"
LIMIT = {"apps": [MINE], "recordGroups": [], "records": []}
FOLDER_LIMIT = {"apps": [], "recordGroups": [], "records": ["folder-in-kb-other"]}
REFUSAL = {"detail": not_found("This connector")}
CONNECTOR_ID = re.compile(r"connector_?id", re.IGNORECASE)


def _takes_a_connector_id(dependant: Dependant) -> bool:
    return any(CONNECTOR_ID.fullmatch(p.alias) for p in (*dependant.path_params, *dependant.query_params)) or any(
        _takes_a_connector_id(d) for d in dependant.dependencies)


# The two routers with connector ids that the token-policy inventory does not list.
_ALL_ROUTES = [
    *(route for _, route in _mounted_routes()),
    *user_access_router.user_access_router.routes, *permission_explain_router.routes,
]
ROUTES: list[tuple[str, str, APIRoute]] = [
    (method, route.path, route)
    for route in _ALL_ROUTES if _takes_a_connector_id(route.dependant)
    for method in sorted((route.methods or set()) - {"HEAD", "OPTIONS"})
]
IDS = [f"{method} {path}" for method, path, _ in ROUTES]


def _refusal(route: APIRoute) -> tuple[int, dict[str, str]]:
    """What a limited token hears for any id outside its limit. A route for sign-in sessions alone turns every token away
    before it looks at the id."""
    if any(d.call is require_interactive_session for d in route.dependant.dependencies):
        return 403, {"detail": SESSION_ONLY_DETAIL}
    return 404, REFUSAL


def _doc(connector_id: str) -> dict[str, Any] | None:
    if connector_id not in (MINE, OTHER):
        return None
    return {"_key": connector_id, "id": connector_id, "type": "KB", "name": connector_id, "isActive": True, "scope": "team",
            "createdBy": "u1", "orgId": "o1", "status": "IDLE"}


class Service:
    """The connectors service with every store and broker a recording stand-in that knows two collections."""

    def __init__(self, limit: dict[str, list[str]] | None) -> None:
        async def instance(connector_id: str, *_: object, **__: object) -> dict[str, Any] | None:
            return _doc(connector_id)

        self.graph = AsyncMock()
        self.graph.get_document = AsyncMock(side_effect=instance)
        self.graph.get_user_by_user_id.return_value = {"_key": "uk1", "userId": "u1", "email": "u@example.com"}
        self.graph.get_user_kb_permission.return_value = "OWNER"
        self.graph.get_connector_stats.return_value = {"success": True, "data": {"connectorId": "x", "stats": {"total": 3}}}
        self.registry = MagicMock(
            get_connector_instance=AsyncMock(side_effect=instance),
            get_connector_instance_for_view=AsyncMock(side_effect=instance),
            get_connector_instance_for_deletion=AsyncMock(side_effect=instance),
            belongs_to_org=AsyncMock(return_value=True),
        )
        self.kafka = AsyncMock()
        self.app = FastAPI()
        self.app.container = MagicMock()
        self.app.container.logger.return_value = logging.getLogger("app.test.knowledge_limit")
        self.app.container.kafka_service.return_value = self.kafka
        self.app.container.config_service.return_value = AsyncMock()
        self.app.state.graph_provider, self.app.state.connector_registry = self.graph, self.registry
        user: dict[str, Any] = {
            "userId": "u1", "orgId": "o1", "role": "admin", "token_type": AuthTokenType.REGULAR.value, "isOAuth": True,
            "oauthScopes": [s.value for s in OAuthScopes],
        }
        if limit is not None:
            user["knowledgeLimit"] = limit

        @self.app.middleware("http")
        async def authenticate(request: Request, call_next: Any) -> Any:  # noqa: ANN401
            request.state.user = dict(user)
            with bind(OrgContext("o1", "u1", "user", "jwt", "-")):
                return await call_next(request)

        self.app.dependency_overrides[routes.get_kafka_service] = lambda: self.kafka

    def mount(self, route: APIRoute) -> None:
        # Through the router, so the overrides above reach the route's dependencies.
        self.app.add_api_route(route.path, route.endpoint, methods=list(route.methods), dependencies=route.dependencies)

    async def call(self, method: str, path: str, connector_id: str) -> httpx.Response:
        url = re.sub(r"\{\w+\}", "x", path.replace("{connector_id}", connector_id))
        params = {} if "{connector_id}" in path else {"connector_id": connector_id}
        transport = httpx.ASGITransport(app=self.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, params=params, json=None if method == "GET" else {})

    def nothing_was_asked(self) -> bool:
        return not (self.graph.mock_calls or self.registry.mock_calls or self.kafka.mock_calls)


def test_the_table_holds_the_routes_that_matter() -> None:
    """A table that finds nothing would pass for the wrong reason."""
    assert {
        "GET /api/v1/stats", "POST /api/v1/connectors/{connector_id}/reindex", "GET /api/v1/connectors/{connector_id}",
        "DELETE /api/v1/connectors/{connector_id}", "GET /api/v1/connectors/{connector_id}/permissions/explain",
        "POST /api/v1/connectors/{connector_id}/user-access",
    } <= set(IDS)


@pytest.mark.parametrize(("method", "path", "route"), ROUTES, ids=IDS)
@pytest.mark.parametrize("limit", [LIMIT, FOLDER_LIMIT], ids=["another collection", "a folder inside it"])
async def test_a_connector_outside_the_limit_answers_as_an_unknown_id(
    limit: dict[str, list[str]], method: str, path: str, route: APIRoute,
) -> None:
    service = Service(limit)
    service.mount(route)
    outside, unknown = await service.call(method, path, OTHER), await service.call(method, path, MADE_UP)
    assert (outside.status_code, outside.json()) == _refusal(route)
    assert (unknown.status_code, unknown.json()) == _refusal(route)
    assert service.nothing_was_asked()


def test_only_the_admin_routes_of_a_custom_source_turn_every_token_away() -> None:
    """The other answer above is for these routes alone: any other route that gives it is looked at first."""
    alone = {path for _, path, route in ROUTES if _refusal(route)[0] == 403}
    assert alone
    assert all(path.startswith("/api/v1/connectors/{connector_id}/ingest-admin/") for path in alone)


@pytest.mark.parametrize(("method", "path", "route"), ROUTES, ids=IDS)
@pytest.mark.parametrize(("limit", "target"), [(LIMIT, MINE), (None, OTHER)], ids=["inside the limit", "no limit"])
async def test_the_limit_lets_through_what_it_names_and_a_token_without_one(
    limit: dict[str, list[str]] | None, target: str, method: str, path: str, route: APIRoute,
) -> None:
    service = Service(limit)
    service.mount(route)
    assert (await service.call(method, path, target)).json() != REFUSAL


def _route(method: str, path: str) -> APIRoute:
    return next(r for m, p, r in ROUTES if (m, p) == (method, path))


@pytest.mark.parametrize(("limit", "target"), [(LIMIT, MINE), (None, OTHER)], ids=["inside the limit", "no limit"])
async def test_stats_and_reindex_work_as_before(limit: dict[str, list[str]] | None, target: str) -> None:
    service = Service(limit)
    stats, reindex = ("GET", "/api/v1/stats"), ("POST", "/api/v1/connectors/{connector_id}/reindex")
    service.mount(_route(*stats))
    service.mount(_route(*reindex))
    counted = await service.call(*stats, target)
    assert (counted.status_code, counted.json()["data"]["stats"]) == (200, {"total": 3})
    started = await service.call(*reindex, target)
    assert (started.status_code, started.json()["connectorId"]) == (200, target)
    service.kafka.publish_event.assert_awaited_once()


def _request(limit: dict[str, list[str]] | None, **registry: object) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1", "role": "admin", "isOAuth": True}
    if limit is not None:
        request.state.user["knowledgeLimit"] = limit
    request.app.state.connector_registry = MagicMock(**registry)
    request.app.state.graph_provider = AsyncMock()
    return request


@pytest.mark.parametrize(("limit", "shown"), [(LIMIT, [MINE]), (None, [MINE, OTHER])], ids=["limited", "no limit"])
@pytest.mark.parametrize("name", ["active", "inactive"])
async def test_an_unpaged_connector_list_names_only_what_the_limit_names(
    name: str, limit: dict[str, list[str]] | None, shown: list[str],
) -> None:
    rows = AsyncMock(return_value=[_doc(MINE), _doc(OTHER)])
    request = _request(limit, get_active_connector_instances=rows, get_inactive_connector_instances=rows)
    read = {"active": routes.get_active_connector_instances, "inactive": routes.get_inactive_connector_instances}[name]
    assert [c["_key"] for c in (await read(request))["connectors"]] == shown


# More rows than one batch reads; the limit names three of them, spread over the listing.
ROWS = [{"_key": f"c-{i:03}", "id": f"c-{i:03}", "name": f"Name {i}"} for i in range(250)]
NAMED = ["c-005", "c-150", "c-249"]
PAGED = ["instances", "configured", "agents", "collections"]


async def _listing(*_: object, page: int, limit: int, key: str = "connectors", **__: object) -> dict[str, Any]:
    end = page * limit
    has_next = end < len(ROWS)
    return {key: ROWS[end - limit:end], "pagination": {
        "page": page, "limit": limit, "totalCount": len(ROWS), "totalPages": -(-len(ROWS) // limit),
        "hasPrev": page > 1, "hasNext": has_next, "prevPage": page - 1 or None, "nextPage": page + 1 if has_next else None,
    }}


async def _page_of(
    name: str, limit: dict[str, list[str]] | None, page: int, reads: list[int] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """A page of the listing; ``reads`` collects the page number of every read made for it."""
    paged = {"page": page, "limit": 2, "search": None}

    async def listing(*args: object, page: int, limit: int, **kwargs: object) -> dict[str, Any]:
        if reads is not None:
            reads.append(page)
        return await _listing(*args, page=page, limit=limit, **kwargs)

    read = AsyncMock(side_effect=listing)
    request = _request(limit, get_all_connector_instances=read, get_configured_connector_instances=read,
                       get_active_agent_connector_instances=read)
    if name == "collections":
        request.app.state.graph_provider = _graph()
        service = MagicMock(list_user_knowledge_bases=AsyncMock(side_effect=partial(listing, key="knowledgeBases")))
        answer = await list_user_knowledge_bases(
            request=request, **paged, permissions=None, sort_by="name", sort_order="asc", kb_service=service)
        return [c["id"] for c in answer["knowledgeBases"]], answer["pagination"]
    if name == "instances":
        answer = await routes.get_connector_instances(
            request, scope=None, **paged, is_authenticated=None, is_active=None, connector_type=None)
    elif name == "configured":
        answer = (await routes.get_configured_connector_instances(request, scope=None, **paged))["connectors"]
    else:
        answer = await routes.get_active_agent_instances(request, scope=None, **paged)
    return [c["_key"] for c in answer["connectors"]], answer["pagination"]


@pytest.fixture
def _collections_in_the_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    for row in ROWS:
        monkeypatch.setitem(GRAPH_ROWS, row["id"], {"id": row["id"]})


@pytest.mark.usefixtures("_collections_in_the_graph")
@pytest.mark.parametrize("name", PAGED)
async def test_a_paged_list_pages_and_counts_only_what_the_limit_names(name: str) -> None:
    limit = {"apps": NAMED, "recordGroups": [], "records": []}
    first, paging = await _page_of(name, limit, 1)
    assert first == NAMED[:2]
    assert paging == {"page": 1, "limit": 2, "totalCount": 3, "totalPages": 2, "hasPrev": False, "hasNext": True,
                      "prevPage": None, "nextPage": 2}
    second, paging = await _page_of(name, limit, 2)
    assert second == NAMED[2:]
    assert (paging["totalCount"], paging["hasNext"], paging["prevPage"], paging["nextPage"]) == (3, False, 1, None)


@pytest.mark.usefixtures("_collections_in_the_graph")
@pytest.mark.parametrize("name", PAGED)
@pytest.mark.parametrize(("limit", "shown", "batches"), [
    ({"apps": ["c-005", "c-150"], "recordGroups": [], "records": []}, ["c-005", "c-150"], [1, 2]),
    ({"apps": ["c-005", "c-gone"], "recordGroups": [], "records": []}, ["c-005"], [1, 2, 3]),
    ({"apps": [], "recordGroups": ["group-in-c-005"], "records": ["folder-in-c-150"]}, [], [1]),
], ids=["every one found", "one that is not in the listing", "none named whole"])
async def test_a_paged_list_reads_no_further_than_what_the_limit_names(
    name: str, limit: dict[str, list[str]], shown: list[str], batches: list[int],
) -> None:
    reads: list[int] = []
    rows, paging = await _page_of(name, limit, 1, reads)
    assert (rows, paging["totalCount"], paging["totalPages"], paging["hasNext"]) == (shown, len(shown), bool(shown), False)
    assert reads == batches


@pytest.mark.parametrize("name", PAGED)
async def test_a_paged_list_without_a_limit_is_the_read_itself(name: str) -> None:
    rows, paging = await _page_of(name, None, 2)
    assert rows == ["c-002", "c-003"]
    assert paging == (await _listing(page=2, limit=2))["pagination"]


@pytest.mark.parametrize(("limit", "shown"), [(LIMIT, [MINE]), (None, [MINE, OTHER])], ids=["limited", "no limit"])
async def test_my_per_user_connectors_names_only_what_the_limit_names(
    monkeypatch: pytest.MonkeyPatch, limit: dict[str, list[str]] | None, shown: list[str],
) -> None:
    request, graph = _request(limit), AsyncMock()
    (kind,) = user_access_router._SUPPORTED_TYPES
    graph.get_user_by_user_id.return_value = {"_key": "uk1", "userId": "u1", "email": "u@example.com"}
    graph.get_filtered_connector_instances.return_value = ([{**(_doc(i) or {}), "type": kind} for i in (MINE, OTHER)], 2)
    request.app.container.config_service.return_value = AsyncMock()
    monkeypatch.setattr(user_access_router, "is_per_user", lambda _: True)
    monkeypatch.setattr(user_access_router, "has_oauth_app", lambda _: True)
    monkeypatch.setattr(user_access_router, "get_connection", AsyncMock(return_value=None))
    monkeypatch.setattr(user_access_router, "get_invite", AsyncMock(return_value=None))
    with bind(OrgContext("o1", "u1", "user", "jwt", "-")):
        answer = await user_access_router.list_my_per_user_connectors(request, graph)
    assert [c["connectorId"] for c in answer["connectors"]] == shown


async def test_my_per_user_connectors_finds_a_named_one_past_the_first_page(monkeypatch: pytest.MonkeyPatch) -> None:
    (kind,) = user_access_router._SUPPORTED_TYPES
    documents = [{**(_doc(OTHER) or {}), "_key": f"c-{i:03}", "id": f"c-{i:03}", "type": kind} for i in range(250)]

    async def instances(*, skip: int = 0, limit: int, **_: object) -> tuple[list[dict[str, Any]], int]:
        return documents[skip:skip + limit], len(documents)

    request, graph = _request({**LIMIT, "apps": ["c-240"]}), AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "uk1", "userId": "u1", "email": "u@example.com"}
    graph.get_filtered_connector_instances.side_effect = instances
    request.app.container.config_service.return_value = AsyncMock()
    monkeypatch.setattr(user_access_router, "is_per_user", lambda _: True)
    monkeypatch.setattr(user_access_router, "has_oauth_app", lambda _: True)
    monkeypatch.setattr(user_access_router, "get_connection", AsyncMock(return_value=None))
    monkeypatch.setattr(user_access_router, "get_invite", AsyncMock(return_value=None))
    with bind(OrgContext("o1", "u1", "user", "jwt", "-")):
        answer = await user_access_router.list_my_per_user_connectors(request, graph)
    assert [c["connectorId"] for c in answer["connectors"]] == ["c-240"]


@pytest.mark.parametrize("own_account", [False, True], ids=["the connector's sign-in", "a person's own sign-in"])
async def test_the_oauth_callback_answers_a_connector_outside_the_limit_as_an_unknown_id(
    monkeypatch: pytest.MonkeyPatch, own_account: bool,
) -> None:
    monkeypatch.setattr(routes, "_get_settings_base_path", AsyncMock(return_value="/settings"))
    finish = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(user_access_router, "complete_user_sign_in", finish)

    async def callback(connector_id: str) -> dict[str, Any]:
        request = _request(LIMIT, get_connector_instance=AsyncMock(return_value=None))
        state = {"state": "s", "connector_id": connector_id, **({"userAccess": True} if own_account else {})}
        answer = await routes.handle_oauth_callback(
            request, code="c", state=base64.urlsafe_b64encode(json.dumps(state).encode()).decode(), error=None,
            base_url="https://app.example", graph_provider=AsyncMock())
        asked = request.app.state.connector_registry.get_connector_instance.await_count + finish.await_count
        finish.reset_mock()
        return {**answer, "asked": asked}

    outside = await callback(OTHER)
    assert (outside["error"], outside["asked"]) == ("instance_not_found", 0)
    assert outside == await callback(MADE_UP)
    assert (await callback(MINE))["asked"] == 1


async def test_a_connection_test_does_not_use_the_saved_settings_of_a_connector_outside_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes, "check_beta_connector_access", AsyncMock())
    monkeypatch.setattr(routes, "_connection_check_class", MagicMock())
    monkeypatch.setattr(routes, "_secret_auth_field_names", AsyncMock(return_value=set()))
    reached = AsyncMock(side_effect=HTTPException(status_code=418))
    monkeypatch.setattr(routes, "get_validated_connector_instance", reached)

    async def status(limit: dict[str, list[str]] | None, connector_id: str) -> int:
        request = _request(limit, get_connector_metadata=AsyncMock(return_value={"scope": ["personal", "team"]}))
        monkeypatch.setattr(routes, "read_json_object", AsyncMock(return_value={"auth": {}, "connectorId": connector_id}))
        with pytest.raises(HTTPException) as refused:
            await routes.check_connector_connection("Notion", request)
        return refused.value.status_code

    assert await status(LIMIT, OTHER) == await status(LIMIT, MADE_UP) == 404
    reached.assert_not_awaited()
    assert await status(LIMIT, MINE) == await status(None, OTHER) == 418


@pytest.mark.parametrize("job", ["cleanup", "reindex"])
def test_a_job_over_every_connector_refuses_a_limited_token(job: str) -> None:
    (route,) = [r for _, r in _mounted_routes() if r.path == f"/api/v1/connectors/vector-store/{job}"]
    assert refuse_any_connection_limit in [d.dependency for d in route.dependencies]


@pytest.mark.parametrize("limit", [LIMIT, FOLDER_LIMIT], ids=["a collection", "a folder"])
async def test_a_limited_token_creates_no_connector(limit: dict[str, list[str]]) -> None:
    (route,) = [r for _, r in _mounted_routes() if r.path == "/api/v1/connectors/" and "POST" in r.methods]
    body = {"connectorType": "Web", "instanceName": "Site", "scope": "personal"}

    async def create(token_limit: dict[str, list[str]] | None) -> tuple[httpx.Response, Service]:
        service = Service(token_limit)
        service.registry.get_connector_metadata = AsyncMock(return_value=None)
        service.mount(route)
        transport = httpx.ASGITransport(app=service.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(route.path, json=body), service

    refused, service = await create(limit)
    assert (refused.status_code, refused.json()) == (403, {"detail": CANNOT_ADD_SOURCE_MESSAGE})
    assert service.nothing_was_asked()
    reached, service = await create(None)
    assert reached.status_code == 404  # the handler's own answer for a type it does not have
    service.registry.get_connector_metadata.assert_awaited_once()


@pytest.mark.parametrize("limit", [LIMIT, FOLDER_LIMIT], ids=["a collection", "a folder"])
@pytest.mark.parametrize("body", [{"kbName": "Notes"}, {"kbName": "Notes", "isHidden": True}], ids=["listed", "hidden"])
async def test_a_limited_token_creates_no_collection(limit: dict[str, list[str]], body: dict[str, Any]) -> None:
    (route,) = [r for _, r in _mounted_routes() if r.path == "/api/v1/kb/" and "POST" in r.methods]

    async def create(token_limit: dict[str, list[str]] | None) -> tuple[httpx.Response, AsyncMock]:
        service, collections = Service(token_limit), AsyncMock()
        collections.create_knowledge_base.return_value = {"success": False, "code": 418, "reason": "reached"}
        service.app.dependency_overrides[get_kb_service] = lambda: collections
        service.mount(route)
        transport = httpx.ASGITransport(app=service.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(route.path, json=body), collections

    refused, collections = await create(limit)
    assert (refused.status_code, refused.json()) == (403, {"detail": CANNOT_ADD_SOURCE_MESSAGE})
    collections.create_knowledge_base.assert_not_awaited()
    assert (await create(None))[0].status_code == 418


async def test_a_row_that_moves_between_two_reads_is_listed_once() -> None:
    async def read(*, page: int, limit: int) -> dict[str, Any]:
        return {"connectors": [{"_key": "c-1"}] if page < 3 else [], "pagination": {"page": page, "limit": limit, "hasNext": page < 3}}

    # "gone" is never seen, so the listing is read to its end.
    request = _request({**LIMIT, "apps": ["c-1", "gone"]})
    result = await page_inside_connection(request, read, key="connectors", page=1, limit=10)  # type: ignore[arg-type]
    assert (result["connectors"], result["pagination"]["totalCount"]) == ([{"_key": "c-1"}], 1)
