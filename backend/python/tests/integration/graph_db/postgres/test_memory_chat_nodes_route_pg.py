"""Memory v2 CHAT-3: the connectors routes Node's chat-node reconciliation calls, end to end on PostgreSQL.

The request is what Node's adapter sends (QA-C34-6): the body is the golden file `ConnectorChatNodes` is pinned to in
`backend/nodejs/apps/tests/modules/agent-harness/connector-chat-nodes.test.ts`, and the bearer token is signed as Node
signs a service token (HS256 with the scoped secret, claims `orgId` and `scopes`). It passes the connectors service's
own authentication (`install_service_auth`, the real JWT check and org binding) into the real route and a migrated
graph. A drift in the body or the token fails here.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import jwt
import pytest
from fastapi import FastAPI

from app.api.middlewares.service_auth import install_service_auth
from app.api.routes import entity
from app.config.constants.service import config_node_constants
from app.core.org_context import for_org
from app.harness.memory_graph import ChatNode, MemoryGraph

from .pg_support import StandInProvider, new_org

pytestmark = pytest.mark.integration

GOLDEN = Path(__file__).parents[3] / "fixtures" / "memory" / "chat_nodes_sync_request.json"
URL = "/api/v1/entity/internal/memory/chat-nodes"
SECRETS = {"jwtSecret": "user-secret-for-the-test", "scopedJwtSecret": "scoped-secret-for-the-test"}


class _Config:
    async def get_config(self, key: str, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        return SECRETS if key == config_node_constants.SECRET_KEYS.value else None


def _per_request(api: FastAPI):  # noqa: ANN202
    """Each request in a context of its own, as a server runs it (this client runs them all in the test's task)."""
    async def run(scope, receive, send) -> None:
        await asyncio.create_task(api(scope, receive, send), context=contextvars.Context())
    return run


def _app(provider: object) -> FastAPI:
    api = FastAPI()
    api.state.graph_provider = provider
    log = logging.getLogger("chat-nodes-route")
    api.container = SimpleNamespace(logger=lambda: log, config_service=lambda: _Config())  # type: ignore[attr-defined]
    install_service_auth(api, ())
    api.include_router(entity.router)
    return api


def _node_token(org: str | None, *scopes: str, secret: str = SECRETS["scopedJwtSecret"]) -> dict[str, str]:
    """As Node's `AuthTokenService.generateScopedToken` signs one: the payload, `iat` and `exp`."""
    now = int(time.time())
    claims: dict[str, Any] = {"scopes": list(scopes), "iat": now, "exp": now + 300}
    if org is not None:
        claims["orgId"] = org
    return {"Authorization": f"Bearer {jwt.encode(claims, secret, algorithm='HS256')}"}


async def test_nodes_adapter_body_and_token_reach_the_graph_through_the_real_route(pg_db) -> None:
    provider = StandInProvider(logging.getLogger("chat-nodes-route"), pg_db)
    org, other = new_org(), new_org()
    body = json.loads(GOLDEN.read_text())
    with for_org(org, job="test"):
        await MemoryGraph(provider).put_chat_nodes(org, [ChatNode("chat:ddd", 1, 1)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_per_request(_app(provider))), base_url="http://connectors") as c:
        answer = await c.post(URL, json=body, headers=_node_token(org, "memory:graph"))
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"put": 3, "removed": 1}
        listed = await c.get(URL, params={"limit": 10}, headers=_node_token(org, "memory:graph"))
        assert listed.json() == {"ids": ["chat:aaa", "chat:bbb", "chat:ccc"]}
        page = await c.get(URL, params={"after": "chat:aaa", "limit": 1}, headers=_node_token(org, "memory:graph"))
        assert page.json() == {"ids": ["chat:bbb"]}
        # The org is the token's: another org's token sees none of them and removes none.
        assert (await c.get(URL, headers=_node_token(other, "memory:graph"))).json() == {"ids": []}
        gone = await c.post(URL, json={"remove": ["chat:aaa"]}, headers=_node_token(other, "memory:graph"))
        assert gone.json() == {"put": 0, "removed": 0}

        # Who may call: no token, a wrong signature, a service token without the scope or without an org.
        assert (await c.get(URL)).status_code == 401
        assert (await c.get(URL, headers=_node_token(org, "memory:graph", secret="not-the-secret"))).status_code == 401
        assert (await c.get(URL, headers=_node_token(org, "principal:erase"))).status_code == 403
        assert (await c.get(URL, headers=_node_token(None, "memory:graph"))).status_code == 401
        # The body names chat record ids and whole-millisecond dates only.
        for bad in ({**body, "orgId": other}, {"put": [{"recordId": "chat:x", "createdAt": 1.5}]},
                    {"put": [{"recordId": "chat:x", "content": "text"}]}):
            assert (await c.post(URL, json=bad, headers=_node_token(org, "memory:graph"))).status_code == 422
    with for_org(org, job="test"):
        assert await MemoryGraph(provider).chat_node_ids(org) == ["chat:aaa", "chat:bbb", "chat:ccc"]
        await MemoryGraph(provider).remove_chat_nodes(org, ["chat:aaa", "chat:bbb", "chat:ccc"])
