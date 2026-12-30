"""A HUNG graph store (accepts, never answers) gets a 503 + Retry-After at the code-graph deadline (Neo4j, ArangoDB).

By default every query call of the client waits until the release (inside the client's own bounded read). With
GRAPH_HANG_PAUSE_CMD and GRAPH_HANG_UNPAUSE_CMD set (e.g. ``docker pause <container>``), the store itself is paused;
GRAPH_HANG_BACKEND picks which backend the commands apply to. The store is released after HANG_CAP_S whatever happens,
so a missing deadline fails the test instead of hanging it. After the release the next call must answer normally: a
cancelled read must not leave the driver or the pool unusable.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import subprocess
import threading
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from app.agents.actions.code_graph.repos import list_code_repos
from app.api.routes import code_graph as routes
from app.config.constants.arangodb import CollectionNames
from tests.integration.graph_db.test_code_graph_real_backends import (  # noqa: F401
    _grant,
    _Repo,
    repo,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]

DEADLINE_S = 3.0
HANG_CAP_S = 20.0
_DEADLINE_EVENT = {"/repos": "code_graph.repo_listing_deadline_exceeded", "/read": "code_graph.tool_deadline_exceeded"}


def _events(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The code-graph route lines of the call (``*_deadline_exceeded``, or a store-side ``*_failed``)."""
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("code_graph.")]


class _Container:
    def __init__(self, graph) -> None:
        self._graph = graph

    async def graph_provider(self):  # noqa: ANN202
        return self._graph

    def logger(self):  # noqa: ANN202
        return logging.getLogger("code-graph-hang-it")

    def config_service(self) -> None:
        return None


def _client(graph, org_id: str, user_id: str) -> httpx.AsyncClient:
    """Requests run on the test's own loop, as in production: the recovery call reuses the hung call's session."""
    app = FastAPI()
    app.container = _Container(graph)

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = {"orgId": org_id, "userId": user_id}
        return await call_next(request)

    app.include_router(routes.router, prefix="/api/v1")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=110)


async def _listable(repo: _Repo, user_id: str) -> None:  # noqa: F811
    """What list_code_repos needs beyond the fixture: the org, its app edge, a code group and belongsTo edges."""
    await _grant(repo, f"u-{user_id}", user_id)
    g = repo.graph
    await g.batch_upsert_nodes(
        [{"id": repo.group_id, "orgId": repo.org_id, "connectorId": repo.connector_id, "groupName": "acme/shop",
          "connectorName": "GITHUB", "groupType": "REPOSITORY", "externalGroupId": "1-code-repository",
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
        collection=CollectionNames.RECORD_GROUPS.value,
    )
    await g.batch_upsert_nodes(
        [{"id": repo.org_id, "accountType": "enterprise", "name": "Acme", "isActive": True,
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
        collection=CollectionNames.ORGS.value,
    )

    def edge(f: str, fc: str, t: str, tc: str) -> dict:
        return {"from_id": f, "from_collection": fc, "to_id": t, "to_collection": tc, "createdAtTimestamp": 1}

    await g.batch_create_edges(
        [edge(repo.org_id, CollectionNames.ORGS.value, repo.connector_id, CollectionNames.APPS.value)],
        collection=CollectionNames.ORG_APP_RELATION.value,
    )
    await g.batch_create_edges(
        [edge(rid, CollectionNames.RECORDS.value, repo.group_id, CollectionNames.RECORD_GROUPS.value)
         for rid in repo.record_ids.values()],
        collection=CollectionNames.BELONGS_TO.value,
    )


def _released_after(seconds: float, unpause: str | None) -> threading.Event:
    released = threading.Event()

    def release() -> None:
        if not released.wait(seconds) and unpause:
            subprocess.run(unpause, shell=True, check=False, timeout=60)  # operator-set command
        released.set()
    threading.Thread(target=release, daemon=True).start()
    return released


@pytest.mark.parametrize("mid_call", [False, True], ids=["from-the-start", "mid-call"])
async def test_a_hung_store_is_a_503_at_the_deadline_and_the_next_call_works(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mid_call: bool,  # noqa: F811
) -> None:
    """``mid_call``: the store hangs at the call's second query, after the first one answered."""
    caplog.set_level(logging.WARNING)
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    await _listable(repo, user_id)
    assert [r.name for r in await list_code_repos(repo.graph, repo.org_id, user_id)] == ["acme/shop"]
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: None)
    async with _client(repo.graph, repo.org_id, user_id) as client:
        await _hang_each_route(repo, client, monkeypatch, caplog, mid_call)


async def _hang_each_route(repo: _Repo, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                           caplog: pytest.LogCaptureFixture, mid_call: bool) -> None:
    path = next(iter(repo.record_ids))
    assert (await client.get("/api/v1/code-graph/repos")).json()["repos"][0]["repo"] == "acme/shop"

    pause, unpause = os.environ.get("GRAPH_HANG_PAUSE_CMD"), os.environ.get("GRAPH_HANG_UNPAUSE_CMD")
    real = bool(pause) and repo.backend == os.environ.get("GRAPH_HANG_BACKEND", repo.backend)
    owner, name = ((repo.graph.client, "_execute_query") if repo.backend == "neo4j"
                   else (repo.graph.http_client, "_execute_aql"))
    answers = []
    for route, call in (("/repos", lambda: client.get("/api/v1/code-graph/repos")),
                        ("/read", lambda: client.post("/api/v1/code-graph/read",
                                                      json={"repo": "acme/shop", "file_path": path}))):
        with monkeypatch.context() as m:
            released = _released_after(HANG_CAP_S, unpause if real else None)
            inner, queries = getattr(owner, name), itertools.count()

            async def hang(*a: object, released: threading.Event = released, inner=inner, queries=queries,
                           **k: object) -> object:
                if next(queries) == int(mid_call):
                    if real:
                        subprocess.run(pause, shell=True, check=True, timeout=60)  # operator-set command
                    else:
                        while not released.is_set():  # noqa: ASYNC110 -- set from the release thread, not this loop
                            await asyncio.sleep(0.05)
                return await inner(*a, **k)
            m.setattr(owner, name, hang)
            caplog.clear()
            started = time.monotonic()
            res = await call()
            took = time.monotonic() - started
            if real and not released.is_set():
                subprocess.run(unpause, shell=True, check=False, timeout=60)  # may race the release thread
            released.set()
        print(f"hang {repo.backend} mid_call={mid_call} {route}: {res.status_code} Retry-After={res.headers.get('Retry-After')} "
              f"took={took:.2f}s {res.text[:120]}")
        answers.append((route, res.status_code, res.headers.get("Retry-After"), res.text, took, _events(caplog)))
    after = await client.get("/api/v1/code-graph/repos")
    print(f"hang {repo.backend} after release: {after.status_code} {after.text[:120]}")
    for route, status, retry_after, text, took, events in answers:
        assert (status, retry_after, json.loads(text)) == (503, "5", {"error": "graph unavailable"}), (route, text)
        assert events == [_DEADLINE_EVENT[route]], (route, events)  # the route's guard answered, not a store limit
        assert took < DEADLINE_S + 6.0, (route, took)  # the deadline plus a cancelled unit's cleanup
    assert after.status_code == 200 and after.json()["repos"][0]["repo"] == "acme/shop"
