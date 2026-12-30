"""With the graph store down, the code-graph routes answer 503 + Retry-After, never "no repos" (Neo4j, ArangoDB).

The store goes down one of two ways. By default every query of the real provider fails (its client's query call
raises), which runs the provider's own error handling as a real outage does. With GRAPH_OUTAGE_STOP_CMD and
GRAPH_OUTAGE_START_CMD set (e.g. ``docker stop it-neo4j``), the store is really stopped and started again; then
GRAPH_OUTAGE_BACKEND names the store they stop. A partial outage (only the queries sent from inside one provider
method fail) shows each soft read on the path on its own.
"""
from __future__ import annotations

import inspect
import logging
import os
import subprocess
import uuid
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app.agents.actions.code_graph.repos import list_code_repos
from app.api.routes import code_graph as routes
from app.config.constants.arangodb import CollectionNames
from tests.integration.graph_db.test_code_graph_real_backends import (  # noqa: F401
    _grant,
    _Repo,
    repo,
)
from tests.support.log_capture import assert_text_free

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


class _Container:
    def __init__(self, graph) -> None:
        self._graph = graph

    async def graph_provider(self) -> object:
        return self._graph

    def logger(self) -> logging.Logger:
        return logging.getLogger("code-graph-outage-it")

    def config_service(self) -> None:
        return None


def _client(graph, org_id: str, user_id: str) -> TestClient:
    app = FastAPI()
    app.container = _Container(graph)

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = {"orgId": org_id, "userId": user_id}
        return await call_next(request)

    app.include_router(routes.router, prefix="/api/v1")
    return TestClient(app)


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


async def _down(*_: object, **__: object) -> None:
    raise ConnectionError("store down")


def _report(label: str, res) -> tuple[int, str | None, str]:
    print(f"outage {label}: {res.status_code} Retry-After={res.headers.get('Retry-After')} {res.text[:160]}")
    return res.status_code, res.headers.get("Retry-After"), res.text


async def test_a_store_outage_is_a_503_with_retry_after_not_no_repos(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    await _listable(repo, user_id)
    assert [r.name for r in await list_code_repos(repo.graph, repo.org_id, user_id)] == ["acme/shop"]
    client = _client(repo.graph, repo.org_id, user_id)
    path = next(iter(repo.record_ids))
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: None)
    assert client.get("/api/v1/code-graph/repos").json()["repos"][0]["repo"] == "acme/shop"

    stop, start = os.environ.get("GRAPH_OUTAGE_STOP_CMD"), os.environ.get("GRAPH_OUTAGE_START_CMD")
    with monkeypatch.context() as m:
        try:  # the stop is inside: a stop that times out after stopping the store still gets the restart
            if stop and repo.backend == os.environ.get("GRAPH_OUTAGE_BACKEND", repo.backend):
                subprocess.run(stop, shell=True, check=True, timeout=60)
            elif repo.backend == "neo4j":
                m.setattr(repo.graph.client, "execute_query", _down)
            else:
                m.setattr(repo.graph.http_client, "execute_aql", _down)
            listed = _report(f"{repo.backend} /repos", client.get("/api/v1/code-graph/repos"))
            read = _report(f"{repo.backend} /read", client.post(
                "/api/v1/code-graph/read", json={"repo": "acme/shop", "file_path": path}))
        finally:
            if stop and start:
                subprocess.run(start, shell=True, check=True, timeout=120)
    for status, retry_after, _text in (listed, read):
        assert (status, retry_after) == (503, "5")


SECRET = "driver-text-10.0.0.7:7687"


def _failing_inside(real: Callable[..., Awaitable[object]], fn_name: str) -> Callable[..., Awaitable[object]]:
    """The store's query call, failing only for the queries sent from inside ``fn_name``."""
    async def wrapped(*a: object, **k: object) -> object:
        if any(f.function == fn_name for f in inspect.stack()):
            raise ConnectionError(SECRET)
        return await real(*a, **k)
    return wrapped


@pytest.mark.parametrize("inside", ["get_records_by_record_group", "read_code_impl"])
async def test_a_partial_outage_is_a_503_with_retry_after_and_logs_no_driver_text(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, inside: str,  # noqa: F811
) -> None:
    """``get_records_by_record_group``: the connector list and groups read, the per-repo access sample does not.
    ``read_code_impl``: the repo resolves, the tool's own reads fail. Both ask the caller to retry."""
    caplog.set_level(logging.DEBUG)
    user_id = f"user-{uuid.uuid4().hex[:8]}"
    await _listable(repo, user_id)
    client = _client(repo.graph, repo.org_id, user_id)
    path = next(iter(repo.record_ids))
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: None)
    with monkeypatch.context() as m:
        if repo.backend == "neo4j":
            m.setattr(repo.graph.client, "execute_query", _failing_inside(repo.graph.client.execute_query, inside))
        else:
            m.setattr(repo.graph.http_client, "execute_aql", _failing_inside(repo.graph.http_client.execute_aql, inside))
        listed = _report(f"{repo.backend} {inside} /repos", client.get("/api/v1/code-graph/repos"))
        read = _report(f"{repo.backend} {inside} /read", client.post(
            "/api/v1/code-graph/read", json={"repo": "acme/shop", "file_path": path}))
    if inside == "read_code_impl":  # /repos reads nothing the tool body reads
        assert listed[0] == 200 and '"acme/shop"' in listed[2] and listed[1] is None
        assert "Failed to read the code (error id " in read[2]
    else:
        assert listed[:2] == (503, "5")
    assert read[:2] == (503, "5")
    assert_text_free(caplog.records, SECRET)
