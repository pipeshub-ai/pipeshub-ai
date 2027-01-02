"""A HUNG graph store (accepts, never answers) on the graph explorer (/graph/*) and the local-repos reads.

Same harness as ``test_code_graph_store_hang_real_backends.py``: by default the client's inner query waits until the
release; with GRAPH_HANG_PAUSE_CMD / GRAPH_HANG_UNPAUSE_CMD (``docker pause <container>``) and GRAPH_HANG_BACKEND the store
itself is paused at the call's first or second query. The release comes after HANG_CAP_S, so a missing deadline fails the
test (200 after ~HANG_CAP_S) instead of hanging it. After the release the next call must answer 200.
Each answers 503 + Retry-After 5 at the deadline. A FAILED connector-stats read is the local-repos graph 503 too, never
"ready" with no records. The PostgreSQL side is ``postgres/test_graph_routes_store_hang_pg.py``.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import os
import subprocess
import threading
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
from app.core.org_context import OrgContext, set_request_context
from app.services.featureflag.config.config import CONFIG
from tests.integration.graph_db.test_code_graph_real_backends import (  # noqa: F401
    _build,
    _Repo,
    repo,
)
from tests.integration.graph_db.test_code_graph_store_hang_real_backends import (
    _listable,
)
from tests.support.config_service import FakeConfigurationService

pytestmark = [pytest.mark.integration, pytest.mark.timeout(240)]

DEADLINE_S = 3.0
HANG_CAP_S = 15.0
KEY = "repo-key-hang-0001"


class _Container:
    def __init__(self, graph) -> None:
        self._graph = graph

    async def graph_provider(self):  # noqa: ANN202
        return self._graph

    def logger(self):  # noqa: ANN202
        return logging.getLogger("graph-hang-it")

    def config_service(self):  # noqa: ANN202
        return FakeConfigurationService(flags={CONFIG.ENABLE_KNOWLEDGE_GRAPH_VIEW: True})


def _graph_view_app(graph, org_id: str, user_id: str) -> FastAPI:
    app = FastAPI()
    app.container = _Container(graph)

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = {"orgId": org_id, "userId": user_id}
        return await call_next(request)

    app.include_router(gv_routes.router, prefix="/api/v1")
    return app


def _local_repos_app(graph, org_id: str, user_id: str, connector_id: str, monkeypatch, tmp_path) -> tuple[FastAPI, dict]:
    """The local-repos router with the connector framework faked (as the unit ``world`` does) and the REAL graph store."""
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.setattr(local_repos, "COMMIT_WAIT_SECONDS", 1.0)
    instances: dict[str, dict] = {}

    class Registry:
        async def get_connector_instance(self, connector_id, user_id, org_id, is_admin):  # noqa: ANN202
            return instances.get(connector_id)

    async def fake_create(request: Request, graph):  # noqa: ANN202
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
        set_request_context(OrgContext(org_id=org_id, user_id=user_id, kind="user", source="jwt", request_id="t"))
        return await call_next(request)

    app.include_router(local_repos.router)
    return app, instances


def _released_after(seconds: float, unpause: str | None) -> threading.Event:
    released = threading.Event()

    def release() -> None:
        if not released.wait(seconds) and unpause:
            subprocess.run(unpause, shell=True, check=False, timeout=60)  # operator-set command
        released.set()
    threading.Thread(target=release, daemon=True).start()
    return released


async def _hung_call(repo: _Repo, monkeypatch, send, mid_call: bool) -> tuple[httpx.Response, float]:  # noqa: F811
    """``send()`` with the store hanging at the call's first (or, ``mid_call``, second) query."""
    pause, unpause = os.environ.get("GRAPH_HANG_PAUSE_CMD"), os.environ.get("GRAPH_HANG_UNPAUSE_CMD")
    real = bool(pause) and repo.backend == os.environ.get("GRAPH_HANG_BACKEND", repo.backend)
    owner, name = ((repo.graph.client, "_execute_query") if repo.backend == "neo4j"
                   else (repo.graph.http_client, "_execute_aql"))
    with monkeypatch.context() as m:
        released = _released_after(HANG_CAP_S, unpause if real else None)
        inner, queries = getattr(owner, name), itertools.count()

        async def hang(*a: object, **k: object) -> object:
            if next(queries) == int(mid_call):
                if real:
                    subprocess.run(pause, shell=True, check=True, timeout=60)
                else:
                    while not released.is_set():  # noqa: ASYNC110
                        await asyncio.sleep(0.05)
            return await inner(*a, **k)
        m.setattr(owner, name, hang)
        started = time.monotonic()
        try:
            res = await send()
        finally:
            took = time.monotonic() - started
            if real and not released.is_set():
                subprocess.run(unpause, shell=True, check=False, timeout=60)
            released.set()
    return res, took


def _show(label: str, res: httpx.Response, took: float) -> None:
    print(f"hang {label}: {res.status_code} Retry-After={res.headers.get('Retry-After')} took={took:.2f}s {res.text[:160]}")


def _assert_deadline_503(label: str, res: httpx.Response, took: float) -> None:
    assert res.status_code == 503 and res.headers.get("Retry-After") == "5", (label, res.status_code, took, res.text[:200])
    assert DEADLINE_S <= took < DEADLINE_S + 1.0, (label, took)


@pytest.mark.parametrize("mid_call", [False, True], ids=["from-the-start", "mid-call"])
async def test_graph_explorer_reads_answer_503_at_the_deadline_when_the_store_hangs(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, mid_call: bool,  # noqa: F811
) -> None:
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    await _build(repo)
    await _listable(repo, user_id)
    node = f"block:{repo.block('src/shop/a.py', 'function:caller')}"
    calls = {
        "/graph/resolve": {"source": "code", "repo": "acme/shop", "filePath": "src/shop/a.py",
                           "qualifiedName": "function:caller"},
        "/graph/expand": {"source": "code", "nodeIds": [node]},
        "/graph/revalidate": {"source": "code", "nodeIds": [node]},
    }
    transport = httpx.ASGITransport(app=_graph_view_app(repo.graph, repo.org_id, user_id))
    async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=120) as client:
        healthy = {p: await client.post(f"/api/v1{p}", json=b) for p, b in calls.items()}
        print({p: (r.status_code, r.text[:120]) for p, r in healthy.items()})
        assert all(r.status_code == 200 for r in healthy.values()), {p: r.text for p, r in healthy.items()}
        monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", str(DEADLINE_S))  # after the healthy calls: a cold store is slow
        answers = []
        for p, b in calls.items():
            answers.append((p, *await _hung_call(repo, monkeypatch, lambda p=p, b=b: client.post(f"/api/v1{p}", json=b),
                                                  mid_call)))
        after = await client.post("/api/v1/graph/expand", json=calls["/graph/expand"])
    for p, res, took in answers:
        _show(f"{repo.backend} mid_call={mid_call} {p}", res, took)
    for p, res, took in answers:
        _assert_deadline_503(f"{repo.backend} mid_call={mid_call} {p}", res, took)
    assert after.status_code == 200, after.text


async def test_local_repos_reads_answer_503_at_the_deadline_when_the_store_hangs(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, tmp_path,  # noqa: F811
) -> None:
    mid_call = False  # this world's status makes one graph read (the connector's stats), so there is no "second query"
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    await _build(repo)
    await _listable(repo, user_id)
    app, instances = _local_repos_app(repo.graph, repo.org_id, user_id, repo.connector_id, monkeypatch, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=120) as client:
        assert (await client.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})).status_code in (200, 201)
        c = (await client.post(f"/api/v1/local-repos/{KEY}/commit")).json()
        instances[repo.connector_id].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1,
                                            lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
        healthy = await client.get("/api/v1/local-repos")
        print("healthy list", healthy.status_code, healthy.text[:300])
        assert healthy.status_code == 200 and healthy.json()["repos"][0]["repoKey"] == KEY
        monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
        answers = [(p, *await _hung_call(repo, monkeypatch, lambda p=p: client.get(p), mid_call))
                   for p in ("/api/v1/local-repos", f"/api/v1/local-repos/{KEY}")]
        after = await client.get("/api/v1/local-repos")
        after_one = await client.get(f"/api/v1/local-repos/{KEY}")
    for p, res, took in answers:
        _show(f"{repo.backend} mid_call={mid_call} GET {p}", res, took)
    for p, res, took in answers:
        _assert_deadline_503(f"{repo.backend} mid_call={mid_call} GET {p}", res, took)
    assert (after.status_code, after.json()) == (200, healthy.json()), after.text  # recovered, not listed as unavailable
    assert after_one.status_code == 200, after_one.text


async def test_a_failed_stats_read_is_the_graph_503_never_ready_with_no_records(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, tmp_path,  # noqa: F811
) -> None:
    """The provider's own failure path (its query raises; it answers ``success: False``) on the real store."""
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    await _build(repo)
    await _listable(repo, user_id)
    app, instances = _local_repos_app(repo.graph, repo.org_id, user_id, repo.connector_id, monkeypatch, tmp_path)
    owner, name = ((repo.graph.client, "_execute_query") if repo.backend == "neo4j"
                   else (repo.graph.http_client, "_execute_aql"))
    real, answered = repo.graph.get_connector_stats, []

    async def failing(*a: object, **k: object) -> dict:
        async def down(*a: object, **k: object) -> object:
            raise ConnectionError("store down")
        with monkeypatch.context() as m:
            m.setattr(owner, name, down)
            out = await real(*a, **k)
        answered.append(out.get("success"))
        return out
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as client:
        await client.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
        c = (await client.post(f"/api/v1/local-repos/{KEY}/commit")).json()
        instances[repo.connector_id].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1,
                                            lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
        assert (await client.get(f"/api/v1/local-repos/{KEY}")).status_code == 200
        monkeypatch.setattr(repo.graph, "get_connector_stats", failing)
        one = await client.get(f"/api/v1/local-repos/{KEY}")
        listed = await client.get("/api/v1/local-repos")
    assert answered == [False, False]  # the provider caught it: the route alone decides what the caller sees
    assert one.status_code == 503 and one.json()["detail"]["reasonCode"] == "graph_unavailable", one.text
    assert [(r["state"], r["reasonCode"]) for r in listed.json()["repos"]] == [("unavailable", "graph_unavailable")], listed.text
