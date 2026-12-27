"""A HUNG PostgreSQL (accepts, never answers) gets a 503 + Retry-After at the code-graph deadline, through KernelDB.

The PostgreSQL side of ``test_code_graph_store_hang_real_backends.py``. By default a statement of the call waits until
the release (before it is sent). With GRAPH_HANG_PAUSE_CMD and GRAPH_HANG_UNPAUSE_CMD set and
GRAPH_HANG_BACKEND=postgres (e.g. ``docker pause <container>``), the server itself is paused. The store is released
after HANG_CAP_S whatever happens. The app runs in the test's own loop (``httpx.ASGITransport``): the KernelDB pool is
tied to the loop that started it. A cancelled unit must leave the pool usable for the next call.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import subprocess
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from app.agents.actions.code_graph.repos import list_code_repos
from app.api.routes import code_graph as routes
from app.core.db import uow
from app.core.org_context import OrgContext, bind
from tests.integration.graph_db.test_code_graph_real_backends import (
    FILES,
    _Repo,
    _write_repo,
)
from tests.integration.graph_db.test_code_graph_store_hang_real_backends import (
    _DEADLINE_EVENT,
    _events,
    _listable,
    _released_after,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]

DEADLINE_S = 3.0
HANG_CAP_S = 20.0


class _Container:
    def __init__(self, graph) -> None:
        self._graph = graph

    async def graph_provider(self):  # noqa: ANN202
        return self._graph

    def logger(self) -> logging.Logger:
        return logging.getLogger("code-graph-hang-pg")

    def config_service(self) -> None:
        return None


def _app(graph, org_id: str, user_id: str) -> FastAPI:
    app = FastAPI()
    app.container = _Container(graph)

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = {"orgId": org_id, "userId": user_id}
        with bind(OrgContext(org_id, user_id, "user", "jwt", "r")):
            return await call_next(request)

    app.include_router(routes.router, prefix="/api/v1")
    return app


@pytest.mark.parametrize("mid_call", [False, True], ids=["from-the-start", "mid-call"])
async def test_a_hung_postgres_is_a_503_at_the_deadline_and_the_next_call_works(
    pg_service_provider, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mid_call: bool,
) -> None:
    """``mid_call``: the store hangs at the call's second statement, after the first one answered."""
    caplog.set_level(logging.WARNING)
    graph = pg_service_provider
    run = uuid.uuid4().hex[:10]
    org_id, connector_id, group_id, user_id = uuid.uuid4().hex[:24], f"conn-cg-{run}", f"g-cg-{run}", f"user-{run}"
    with bind(OrgContext(org_id, None, "job", "job:test", "t")):
        record_ids, blobs = await _write_repo(graph, org_id, connector_id, group_id, FILES)
        await _listable(_Repo(graph, "postgres", org_id, connector_id, group_id, record_ids, blobs), user_id)
    with bind(OrgContext(org_id, user_id, "user", "jwt", "r")):
        assert [r.name for r in await list_code_repos(graph, org_id, user_id)] == ["acme/shop"]
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: None)
    pause, unpause = os.environ.get("GRAPH_HANG_PAUSE_CMD"), os.environ.get("GRAPH_HANG_UNPAUSE_CMD")
    real = bool(pause) and os.environ.get("GRAPH_HANG_BACKEND") == "postgres"
    path = next(iter(record_ids))
    transport = httpx.ASGITransport(app=_app(graph, org_id, user_id))
    answers = []
    async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=110) as client:
        assert (await client.get("/api/v1/code-graph/repos")).json()["repos"][0]["repo"] == "acme/shop"
        for route, kw in (("/repos", {"method": "GET", "url": "/api/v1/code-graph/repos"}),
                          ("/read", {"method": "POST", "url": "/api/v1/code-graph/read",
                                     "json": {"repo": "acme/shop", "file_path": path}})):
            with monkeypatch.context() as m:
                released = _released_after(HANG_CAP_S, unpause if real else None)
                hold, statements = uow.Tx._hold_to_deadline, itertools.count()

                async def hang(self, released=released, hold=hold, statements=statements) -> None:
                    if next(statements) == int(mid_call):
                        if real:
                            subprocess.run(pause, shell=True, check=True, timeout=60)  # operator-set command
                        else:
                            while not released.is_set():  # noqa: ASYNC110 -- set from the release thread, not this loop
                                await asyncio.sleep(0.05)
                    await hold(self)
                m.setattr(uow.Tx, "_hold_to_deadline", hang)
                caplog.clear()
                started = time.monotonic()
                res = await client.request(**kw)
                took = time.monotonic() - started
                if real and not released.is_set():
                    subprocess.run(unpause, shell=True, check=False, timeout=60)  # may race the release thread
                released.set()
            print(f"hang postgres mid_call={mid_call} {route}: {res.status_code} Retry-After={res.headers.get('Retry-After')} "
                  f"took={took:.2f}s {res.text[:120]}")
            answers.append((route, res.status_code, res.headers.get("Retry-After"), res.text, took, _events(caplog)))
        await asyncio.sleep(0.5)
        after = await client.get("/api/v1/code-graph/repos")
        print(f"hang postgres after release: {after.status_code} {after.text[:120]}")
    for route, status, retry_after, text, took, events in answers:
        assert (status, retry_after, json.loads(text)) == (503, "5", {"error": "graph unavailable"}), (route, text)
        assert events == [_DEADLINE_EVENT[route]], (route, events)  # the route's guard answered, not a store limit
        assert took < DEADLINE_S + 6.0, (route, took)  # the deadline plus a cancelled unit's cleanup
    assert after.status_code == 200 and after.json()["repos"][0]["repo"] == "acme/shop"
