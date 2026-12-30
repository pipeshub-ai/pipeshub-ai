"""A JSON POST through query's real ASGI stack gets an answer when authentication read the body (the
replaceUnreadable flag): the plain-ASGI auth middleware replays what it read, so the route's own read does not wait on
a drained receive."""

import asyncio
from typing import Any
from unittest.mock import patch

import httpx
from fastapi import Request

import app.query_main as qm
from app.config.replace_unreadable import bind_grant


async def _auth_that_reads_the_body(request: Request) -> None:
    request.state.user = {"role": "admin", "userId": "u1", "orgId": "o1"}
    await bind_grant(request, request.state.user)  # reads the body to look for the flag


async def test_a_json_post_is_answered_after_auth_read_its_body() -> None:
    async def echo(request: Request) -> dict[str, Any]:
        return await request.json()

    qm.app.add_api_route("/__test/echo", echo, methods=["POST"])
    overrides = {dep.dependency: (lambda: None) for dep in qm._app_dependencies}
    qm.app.dependency_overrides.update(overrides)
    try:
        with patch.object(qm, "authMiddleware", _auth_that_reads_the_body):
            transport = httpx.ASGITransport(app=qm.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://query") as client:
                response = await asyncio.wait_for(
                    client.post("/__test/echo", json={"query": "hi", "replaceUnreadable": True}), timeout=10,
                )
        assert response.status_code == 200
        assert response.json() == {"query": "hi", "replaceUnreadable": True}
    finally:
        qm.app.router.routes[:] = [r for r in qm.app.router.routes if getattr(r, "path", None) != "/__test/echo"]
        for dep in overrides:
            qm.app.dependency_overrides.pop(dep, None)
