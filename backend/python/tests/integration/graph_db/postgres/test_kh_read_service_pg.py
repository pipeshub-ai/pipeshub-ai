"""The Knowledge Hub read service (``app.kh_read_main``) answers every Knowledge Hub request as the connectors service does, writing nothing.

Both real apps, over HTTP (ASGI), on the same PostgreSQL graph: the root listing, the sidebar, All Records page by page, counts, a type filter
and a name search, for every viewer of the Knowledge Hub worlds and some golden ones. Each body and status must be equal, a cursor issued by
one app must page the same on the other, and every request to the read service runs with writes refused (``reads_only``), so a write on its
path fails here. Only the sign-in is faked: it binds the viewer's org and user as the real one does after checking the token.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest

import app.connectors_main as connectors_main
import app.kh_read_main as kh_read_main
from app.core.db.uow import reads_only
from app.core.org_context import OrgContext, set_request_context
from tests.permissions.kh_layer import _Config
from tests.permissions.kh_worlds import KH_WORLDS
from tests.permissions.scenario import load_all

from .test_conformance_kh_pg import KhPgLayer

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]

BASE = "/api/v1/knowledge-hub/nodes"
SORT = {"sort_by": "name", "sort_order": "asc"}
QUERIES: list[dict[str, Any]] = [
    {**SORT},
    {**SORT, "only_containers": "true"},
    {**SORT, "flattened": "true", "limit": "5"},
    {**SORT, "flattened": "true", "limit": "5", "include": "counts"},
    {**SORT, "flattened": "true", "node_types": "record"},
    {**SORT, "q": "re"},
    {"sort_by": "updatedAt", "sort_order": "desc", "flattened": "true", "limit": "7"},
]
MAX_PAGES = 50


async def _signed_in_as(request: Any) -> Any:  # noqa: ANN401
    """What ``authMiddleware`` leaves after a valid token: the caller on ``request.state.user`` and its org bound for the request."""
    user = {"userId": request.headers["x-test-user"], "orgId": request.headers["x-test-org"], "role": "member"}
    request.state.user = user
    set_request_context(OrgContext(org_id=user["orgId"], user_id=user["userId"], kind="user", source="jwt", request_id="kh-read-test"))
    return request


@pytest.fixture
async def apps(pg_service_provider, monkeypatch) -> AsyncIterator[dict[str, httpx.AsyncClient]]:
    container = SimpleNamespace(logger=lambda: logging.getLogger("kh-read-test"), config_service=lambda: _Config())
    monkeypatch.setattr("app.api.middlewares.service_auth.authMiddleware", _signed_in_as)
    clients: dict[str, httpx.AsyncClient] = {}
    for name, module in (("connectors", connectors_main), ("kh_read", kh_read_main)):
        monkeypatch.setattr(module.app, "container", container, raising=False)
        monkeypatch.setattr(module.app.state, "graph_provider", pg_service_provider, raising=False)
        clients[name] = httpx.AsyncClient(transport=httpx.ASGITransport(app=module.app), base_url="http://test")
    # the connectors app's own dependency starts its whole container: the routes under test need only the stand-in above
    monkeypatch.setitem(connectors_main.app.dependency_overrides, connectors_main.get_initialized_container, lambda: container)
    yield clients
    for client in clients.values():
        await client.aclose()


async def _get(clients: dict[str, httpx.AsyncClient], name: str, params: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
    """One request in a task of its own, as a server runs it: what the sign-in binds stays in that request."""
    if name == "kh_read":
        with reads_only():
            return await asyncio.create_task(clients[name].get(BASE, params=params, headers=headers))
    return await asyncio.create_task(clients[name].get(BASE, params=params, headers=headers))


def _body(response: httpx.Response) -> tuple[int, dict[str, Any]]:
    """Status and body without the cursors: a cursor carries its issue time and a sealed boundary, so two issued for one page differ.
    That either one pages the same is checked on its own."""
    body = response.json()
    pagination = body.get("pagination")
    if isinstance(pagination, dict):
        body = {**body, "pagination": {k: v for k, v in pagination.items() if k not in ("nextCursor", "prevCursor")}}
    return response.status_code, body


async def test_the_read_service_answers_every_request_as_the_connectors_service(pg_service_provider, pg_db, apps) -> None:
    layer = KhPgLayer(pg_service_provider, pg_db, not_current=False)
    golden = list(dict.fromkeys(s.final_world() for s in load_all()))[:12]
    worlds = [*KH_WORLDS, *golden]
    compared = listed = 0
    try:
        await layer.preload(worlds)
        for world in worlds:
            ns = await layer._ns(world)
            for viewer in world.users():
                headers = {"x-test-user": ns.id(viewer), "x-test-org": ns.org}
                for query in QUERIES:
                    params: dict[str, Any] = dict(query)
                    for page in range(MAX_PAGES):
                        a = await _get(apps, "connectors", params, headers)
                        b = await _get(apps, "kh_read", params, headers)
                        where = f"{world!r:.60} {viewer} {query} page {page}"
                        assert _body(b) == _body(a), where
                        compared += 1
                        if a.status_code != 200:
                            break
                        listed += len(a.json().get("items") or [])
                        cursor = (a.json().get("pagination") or {}).get("nextCursor")
                        if not cursor:
                            break
                        # the read service's own cursor pages on the connectors service, and the reverse, to the same next page
                        params = {"cursor": cursor}
                        swapped = await _get(apps, "connectors", {"cursor": (b.json().get("pagination") or {}).get("nextCursor")}, headers)
                        own = await _get(apps, "kh_read", params, headers)
                        assert _body(swapped) == _body(own), f"cursor swap: {where}"
                    else:
                        raise AssertionError(f"the listing did not end: {where}")
    finally:
        await layer.release(list(layer._prefix))
    print(f"kh read service: {compared} responses equal, {listed} rows, {len(worlds)} worlds")
    assert listed > 0, "no request listed anything: the worlds were not copied, so nothing was compared"
