"""A HUNG PostgreSQL on /graph/resolve + /graph/expand and GET /local-repos[/{key}]: 503 + Retry-After at the deadline.

Pattern of test_code_graph_store_hang_pg.py: the statement waits (CI mode) or the server is paused
(GRAPH_HANG_BACKEND=postgres) at the call's first or second statement; released after HANG_CAP_S. A cancelled unit\nwaits up to ``ABORT_TIMEOUT_S`` (5 s) for its rollback, so the answer comes up to that long after the deadline.
"""
from __future__ import annotations

import asyncio
import itertools
import os
import subprocess
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from app.api.routes import graph_view as gv_routes
from app.api.routes import local_repos
from app.connectors.sources.local_repo import store
from app.core.db import uow
from app.core.org_context import OrgContext, bind
from app.services.featureflag.config.config import CONFIG
from tests.integration.graph_db.test_code_graph_real_backends import (
    FILES,
    _Repo,
    _write_repo,
)
from tests.integration.graph_db.test_code_graph_store_hang_real_backends import (
    _listable,
    _released_after,
)
from tests.support.config_service import FakeConfigurationService

pytestmark = [pytest.mark.integration, pytest.mark.timeout(130)]

DEADLINE_S = 3.0
HANG_CAP_S = 20.0
KEY = "repo-key-pg-hang-0001"


class _Container:
    def __init__(self, graph) -> None:
        self._graph = graph

    async def graph_provider(self):  # noqa: ANN202
        return self._graph

    def config_service(self):  # noqa: ANN202
        return FakeConfigurationService(flags={CONFIG.ENABLE_KNOWLEDGE_GRAPH_VIEW: True})


async def _world(graph):  # noqa: ANN202
    run = uuid.uuid4().hex[:10]
    org_id, connector_id, group_id, user_id = uuid.uuid4().hex[:24], f"conn-cg-{run}", f"g-cg-{run}", f"user-{run}"
    with bind(OrgContext(org_id, None, "job", "job:test", "t")):
        record_ids, blobs = await _write_repo(graph, org_id, connector_id, group_id, FILES)
        await _listable(_Repo(graph, "postgres", org_id, connector_id, group_id, record_ids, blobs), user_id)
    return org_id, connector_id, user_id, record_ids


async def _hung(send, mid_call: bool):  # noqa: ANN202
    pause, unpause = os.environ.get("GRAPH_HANG_PAUSE_CMD"), os.environ.get("GRAPH_HANG_UNPAUSE_CMD")
    real = bool(pause) and os.environ.get("GRAPH_HANG_BACKEND") == "postgres"
    released = _released_after(HANG_CAP_S, unpause if real else None)
    hold, statements = uow.Tx._hold_to_deadline, itertools.count()

    async def hang(self) -> None:
        if next(statements) == int(mid_call):
            if real:
                subprocess.run(pause, shell=True, check=True, timeout=60)
            else:
                while not released.is_set():  # noqa: ASYNC110
                    await asyncio.sleep(0.05)
        await hold(self)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(uow.Tx, "_hold_to_deadline", hang)
        started = time.monotonic()
        try:
            res = await send()
        finally:
            took = time.monotonic() - started
            if real and not released.is_set():
                subprocess.run(unpause, shell=True, check=False, timeout=60)
            released.set()
    return res, took


@pytest.mark.parametrize("mid_call", [False, True], ids=["from-the-start", "mid-call"])
async def test_pg_graph_explorer_hang(pg_service_provider, monkeypatch, mid_call: bool) -> None:
    graph = pg_service_provider
    org_id, _, user_id, record_ids = await _world(graph)
    monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", str(DEADLINE_S))
    app = FastAPI()
    app.container = _Container(graph)

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = {"orgId": org_id, "userId": user_id}
        with bind(OrgContext(org_id, user_id, "user", "jwt", "r")):
            return await call_next(request)
    app.include_router(gv_routes.router, prefix="/api/v1")
    rid = record_ids["src/shop/a.py"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=110) as client:
        ok = await client.post("/api/v1/graph/resolve", json={"source": "code", "recordId": rid})
        assert ok.status_code == 200, ok.text
        node = ok.json()["nodeId"]
        calls = {"/graph/resolve": {"source": "code", "recordId": rid}, "/graph/expand": {"source": "code", "nodeIds": [node]}}
        answers = []
        for p, b in calls.items():
            answers.append((p, *await _hung(lambda p=p, b=b: client.post(f"/api/v1{p}", json=b), mid_call)))
        after = await client.post("/api/v1/graph/expand", json=calls["/graph/expand"])
    for p, res, took in answers:
        print(f"hang pg explorer mid_call={mid_call} {p}: {res.status_code} RA={res.headers.get('Retry-After')} took={took:.2f}s {res.text[:100]}")
    print(f"hang pg after: {after.status_code}")
    for p, res, took in answers:
        assert (res.status_code, res.headers.get("Retry-After")) == (503, "5"), (p, res.text)
        assert DEADLINE_S <= took < DEADLINE_S + uow.ABORT_TIMEOUT_S + 1.0, (p, took)
    assert after.status_code == 200, after.text


async def test_pg_local_repos_hang(pg_service_provider, monkeypatch, tmp_path) -> None:
    graph = pg_service_provider
    org_id, connector_id, user_id, _ = await _world(graph)
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.setattr(local_repos, "COMMIT_WAIT_SECONDS", 1.0)
    instances: dict[str, dict] = {}

    class Registry:
        async def get_connector_instance(self, connector_id, user_id, org_id, is_admin):  # noqa: ANN202
            return instances.get(connector_id)

    async def fake_create(request, graph):  # noqa: ANN202
        instances[connector_id] = {"createdBy": user_id, "name": "shop", "status": None, "isActive": False}
        return {"connector": {"connectorId": connector_id}}

    async def fake_toggle(cid, request, graph):  # noqa: ANN202
        instances[cid]["isActive"] = True
    dispatcher = SimpleNamespace(submit=AsyncMock(), is_running=AsyncMock(return_value=False))
    monkeypatch.setattr(local_repos, "create_connector_instance", fake_create)
    monkeypatch.setattr(local_repos, "toggle_connector_instance", AsyncMock(side_effect=fake_toggle))
    monkeypatch.setattr(local_repos, "update_connector_instance_name", AsyncMock())
    monkeypatch.setattr(local_repos, "get_graph_provider", AsyncMock(return_value=graph))
    monkeypatch.setattr(local_repos, "get_dispatcher", lambda: dispatcher)
    app = FastAPI()
    app.state.connector_registry, app.state.graph_provider = Registry(), graph

    @app.middleware("http")
    async def identify(request: Request, call_next) -> Response:
        request.state.user = {"userId": user_id, "orgId": org_id}
        with bind(OrgContext(org_id, user_id, "user", "jwt", "t")):
            return await call_next(request)
    app.include_router(local_repos.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=110) as client:
        assert (await client.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})).status_code in (200, 201)
        c = (await client.post(f"/api/v1/local-repos/{KEY}/commit")).json()
        instances[connector_id].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1,
                                       lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
        healthy = await client.get("/api/v1/local-repos")
        print("hang pg healthy list", healthy.status_code, healthy.text[:200])
        assert healthy.status_code == 200
        answers = [(p, *await _hung(lambda p=p: client.get(p), False))
                   for p in ("/api/v1/local-repos", f"/api/v1/local-repos/{KEY}")]
        after = await client.get("/api/v1/local-repos")
        after_one = await client.get(f"/api/v1/local-repos/{KEY}")
    for p, res, took in answers:
        print(f"hang pg local-repos {p}: {res.status_code} RA={res.headers.get('Retry-After')} took={took:.2f}s {res.text[:100]}")
    print(f"hang pg after: {after.status_code} {after.text[:120]}")
    for p, res, took in answers:
        assert (res.status_code, res.headers.get("Retry-After")) == (503, "5"), (p, res.text)
        assert DEADLINE_S <= took < DEADLINE_S + uow.ABORT_TIMEOUT_S + 1.0, (p, took)
    assert (after.status_code, after.json()) == (200, healthy.json()), after.text  # recovered, not listed as unavailable
    assert after_one.status_code == 200, after_one.text
