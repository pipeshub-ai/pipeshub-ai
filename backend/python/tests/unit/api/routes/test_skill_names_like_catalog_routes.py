"""`search` and `categories` are skill names like any other: the catalog routes live at `/_search` and
`/_categories`, which no skill name can take (names have no `_`)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.routes import skills as skills_routes
from tests.support.bound_org import bound_like_auth
from tests.support.skill_stores import skill_store
from tests.unit.api.routes.test_skills_custom_lifecycle import _LifecycleGraphProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from fastapi import Response

USER = {"userId": "user-a", "orgId": "org-1"}
NAMES = ("search", "categories")


def _md(name: str) -> str:
    return f"---\nname: {name}\ndescription: Use when {name}\n---\n\nBody of {name}.\n"


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    graph = _LifecycleGraphProvider()
    for name in NAMES:
        await skill_store(graph, "org-1", "user-a").create_skill(name, _md(name))
    app = FastAPI()
    app.container = SimpleNamespace(
        graph_provider=AsyncMock(return_value=graph),
        retrieval_service=AsyncMock(return_value=None),
        logger=MagicMock(return_value=MagicMock()),
        config_service=MagicMock(return_value=MagicMock()),
    )

    @app.middleware("http")
    async def _auth(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.user = dict(USER)
        with bound_like_auth(USER):
            return await call_next(request)

    app.include_router(skills_routes.router, prefix="/api/v1/skills")
    with patch.object(skills_routes, "is_skills_enabled", new=AsyncMock(return_value=True)), \
         patch.object(skills_routes, "_get_user_key", new=AsyncMock(side_effect=lambda uid, *_: uid)), \
         patch.object(skills_routes, "sync_builtin_skills", new=AsyncMock()), \
         patch.object(skills_routes, "fetch_caller_role", new=AsyncMock(
             return_value=CallerRole(CallerRoleStatus.VALID, "member"))):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            yield c


@pytest.mark.parametrize("name", NAMES)
async def test_a_skill_named_like_a_catalog_route_is_read_as_that_skill(client, name) -> None:
    r = await client.get(f"/api/v1/skills/{name}")
    assert r.status_code == 200, r.text
    assert r.json()["name"] == name


async def test_the_catalog_routes_answer_at_their_own_paths(client) -> None:
    found = await client.get("/api/v1/skills/_search", params={"q": "Use when"})
    assert found.status_code == 200, found.text
    assert {m["skill"]["name"] for m in found.json()["results"]} >= set(NAMES)
    listed = await client.get("/api/v1/skills/_categories")
    assert listed.status_code == 200, listed.text
    assert set(listed.json()) == {"categories", "tags"}
