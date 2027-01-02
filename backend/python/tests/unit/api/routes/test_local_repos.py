"""HTTP behaviour of /api/v1/local-repos: identity from the token, scopes, limits, the register/manifest/upload/commit/status flow."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.api.routes import local_repos
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.sync_dispatcher import SubmitResult
from app.connectors.sources.local_repo import budget, cleanup, store
from app.core.org_context import OrgContext, set_request_context
from app.modules.code_graph.version import EDGE_RULES_VERSION
from app.services.graph_db.conditions import NOT_TRUE, Cond
from tests.support.eventually import until
from tests.support.log_capture import failure_line

KEY = "repo-key-0001"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FakeRegistry:
    def __init__(self) -> None:
        self.instances: dict[str, dict] = {}

    async def get_connector_instance(self, connector_id, user_id, org_id, is_admin):
        inst = self.instances.get(connector_id)
        return inst if inst and inst["createdBy"] == user_id else None


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    registry, created = FakeRegistry(), []

    async def fake_create(request: Request, graph):
        body = await request.json()
        user = request.state.user
        cid = f"c{len(created) + 1}"
        registry.instances[cid] = {"createdBy": user["userId"], "name": body["instanceName"], "status": None, "isActive": False}
        created.append(body)
        return {"connector": {"connectorId": cid}}

    stats = {"success": True, "data": {"stats": {"total": 0, "indexingStatus": {}}}}  # the providers' shape
    graph = SimpleNamespace(get_connector_stats=AsyncMock(side_effect=lambda org, cid: stats),
                            get_document=AsyncMock(side_effect=lambda cid, coll, **kw: registry.instances.get(cid)),
                            get_documents_paginated=AsyncMock(return_value=[]))
    submitted = []
    dispatcher = SimpleNamespace(submit=AsyncMock(side_effect=lambda spec: submitted.append(spec)), is_running=AsyncMock(return_value=False))
    monkeypatch.setattr(local_repos, "create_connector_instance", fake_create)
    async def fake_toggle(connector_id, request, graph):
        registry.instances[connector_id]["isActive"] = True
    toggle = AsyncMock(side_effect=fake_toggle)
    monkeypatch.setattr(local_repos, "toggle_connector_instance", toggle)
    monkeypatch.setattr(local_repos, "update_connector_instance_name", AsyncMock())
    monkeypatch.setattr(local_repos, "delete_connector_instance", AsyncMock())
    monkeypatch.setattr(local_repos, "get_graph_provider", AsyncMock(return_value=graph))
    monkeypatch.setattr(local_repos, "get_dispatcher", lambda: dispatcher)
    built = SimpleNamespace(at=10**15)
    monkeypatch.setattr(local_repos, "_graph_status", AsyncMock(side_effect=lambda *a: ("ready", built.at)))
    ask_build = AsyncMock()
    monkeypatch.setattr(local_repos, "_ask_for_owed_build", ask_build)
    app = FastAPI()
    app.state.connector_registry, app.state.graph_provider = registry, graph

    @app.middleware("http")
    async def identify(request: Request, call_next):
        who = request.headers.get("x-test-user", "u1")
        scopes = request.headers.get("x-test-scopes")
        request.state.user = {"userId": who, "orgId": request.headers.get("x-test-claim-org", "org1"), "isOAuth": scopes is not None, "oauthScopes": (scopes or "").split(",")}
        # what the auth layer does for a verified token: the org is bound for the request, and the routes read it from there
        if "x-test-unbound" not in request.headers:
            set_request_context(OrgContext(org_id="org1", user_id=who, kind="user", source="jwt", request_id="t"))
        return await call_next(request)

    app.add_middleware(local_repos.BodyLimit)
    app.include_router(local_repos.router)
    return SimpleNamespace(c=TestClient(app), app=app, graph_module=local_repos, built=built, toggle=toggle, registry=registry, created=created, stats=stats, submitted=submitted, graph=graph,
                           ask_build=ask_build)


def put_files(world, **files: str):
    return world.c.put(f"/api/v1/local-repos/{KEY}/files", json={"files": [{"path": p, "sha256": sha(t), "content": t} for p, t in files.items()]})


def test_register_is_idempotent_and_returns_the_limits(world):
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert r.status_code == 201 and r.json()["created"] is True and r.json()["state"] == "empty"
    assert r.json()["limits"]["maxBatchFiles"] == 100 and r.json()["name"] == "shop"
    again = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert again.status_code == 200 and again.json()["created"] is False and again.json()["connectorId"] == r.json()["connectorId"]
    assert world.toggle.await_count == 1                              # turned on once, not again by the second register
    assert world.created[0]["instanceName"] == f"shop [{hashlib.sha256(KEY.encode()).hexdigest()[:10]}]"
    assert len(world.created) == 1 and world.created[0]["scope"] == "personal" and world.created[0]["connectorType"] == "Local Repository"
    assert world.created[0]["config"]["sync"]["customValues"] == {"repo_key": KEY}


@pytest.mark.parametrize("body", [{"name": "x", "path": "/etc"}, {"name": "x", "root": "/home"}, {"rootPath": "/"}])
def test_a_body_that_names_a_server_path_is_refused(world, body):
    assert world.c.put(f"/api/v1/local-repos/{KEY}", json=body).status_code == 422
    assert world.created == []


@pytest.mark.parametrize("key", ["short", "a" * 65, "has space key", "dot.dot.dot.dot", "semi;colon-key"])
def test_a_malformed_key_is_a_400(world, key):
    assert world.c.put(f"/api/v1/local-repos/{key}", json={"name": "x"}).status_code == 400


def test_manifest_upload_commit_status_flow(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    files = {"a.py": "a = 1\n", "pkg/b.py": "b = 1\n", "node_modules/x.js": "x"}
    m = world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"complete": True, "files": [{"path": p, "sha256": sha(t), "size": len(t)} for p, t in files.items()]}).json()
    assert sorted(m["upload"]) == ["a.py", "pkg/b.py"] and m["rejected"] == [{"path": "node_modules/x.js", "reason": "ignored"}]
    up = put_files(world, **{p: t for p, t in files.items() if p in m["upload"]}).json()
    assert sorted(up["stored"]) == ["a.py", "pkg/b.py"] and up["rejected"] == []
    st = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert st["state"] == "empty" and st["files"] == 2
    c = world.c.post(f"/api/v1/local-repos/{KEY}/commit")
    assert c.status_code == 202 and c.json()["generation"] == 1 and c.json()["state"] == "syncing"
    assert [s.connector_id for s in world.submitted] == ["c1"]
    inst = world.registry.instances["c1"]
    commit_at = c.json()["lastCommitAt"]
    inst.update(lastSyncStartedAtTimestamp=commit_at + 1, lastSyncFinishedAtTimestamp=commit_at + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 2, "indexingStatus": {"QUEUED": 1, "COMPLETED": 1}}
    s = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert s["state"] == "indexing" and s["indexing"]["queued"] == 1
    assert s["indexing"] == {"total": 2, "notStarted": 0, "queued": 1, "inProgress": 0, "completed": 1, "failed": 0, "skipped": 0}
    world.stats["data"]["stats"] = {"total": 2, "indexingStatus": {"COMPLETED": 2}}
    s = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert s["state"] == "ready" and s["syncedGeneration"] == 1 and s["codeGraph"] == "ready"
    inst["lastSyncOutcome"] = "partial"  # it ran to the end: the commit is in, and no other sync is started for it
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "ready"
    inst["lastSyncOutcome"] = "failed"
    inst["lastSyncStartedAtTimestamp"] = commit_at + 2
    inst["lastSyncFinishedAtTimestamp"] = commit_at + 3
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "failed"


def test_a_commit_while_a_sync_ran_before_it_is_not_reported_synced_and_restarts_the_sync(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=1, lastSyncFinishedAtTimestamp=2, lastSyncOutcome="succeeded")
    world.c.post(f"/api/v1/local-repos/{KEY}/commit")
    n = len(world.submitted)
    monkeypatch.setattr(local_repos, "REKICK_AFTER_MS", -1)
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "syncing"
    assert len(world.submitted) == n + 1  # the poll started the run the coalesced commit was waiting for


def test_a_push_while_the_first_empty_sync_runs_is_synced_after_it_without_a_poll(world, monkeypatch):
    """The dispatcher takes no second request for a running connector, and a repository has no saved schedule: the push is kept on
    the connector's row, which the running sync's end reads and starts again."""
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"a.py": "a = 1\n"})
    running = SimpleNamespace(submit=AsyncMock(return_value=SubmitResult.DECLINED_RUNNING), is_running=AsyncMock(return_value=True))
    monkeypatch.setattr(local_repos, "get_dispatcher", lambda: running)
    world.graph.update_node = AsyncMock()
    assert world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()["state"] == "syncing"
    world.graph.update_node.assert_awaited_once_with("c1", CollectionNames.APPS.value, {ConnectorStateKeys.PENDING_RESYNC: True})


def test_a_commit_whose_sync_never_starts_is_reported_stuck_not_syncing_forever(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    world.c.post(f"/api/v1/local-repos/{KEY}/commit")
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "syncing"  # a young commit is just syncing
    monkeypatch.setattr(local_repos, "STUCK_AFTER_MS", -1)
    st = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert st["state"] == "stuck" and "did not start" in st["error"]
    # a sync that is really running is not stuck, however long it takes
    monkeypatch.setattr(local_repos, "get_dispatcher", lambda: SimpleNamespace(submit=AsyncMock(), is_running=AsyncMock(return_value=True)))
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "syncing"


def test_a_run_that_has_started_but_not_finished_is_not_this_commits_outcome(world):
    # The previous run's "succeeded" stays on the app doc until this run ends; it must not be read as this commit's.
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    commit_at = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()["lastCommitAt"]
    inst = world.registry.instances["c1"]
    inst.update(lastSyncStartedAtTimestamp=commit_at + 5, lastSyncFinishedAtTimestamp=commit_at - 100, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 0, "indexingStatus": {}}
    st = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert st["state"] == "syncing" and st["syncedGeneration"] == 0
    inst.update(lastSyncFinishedAtTimestamp=commit_at + 9)  # this run ended
    world.stats["data"]["stats"] = {"total": 1, "indexingStatus": {"COMPLETED": 1}}
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "ready"


def test_never_ready_with_files_pushed_and_no_records(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"a.py": "a = 1\n"})
    world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"complete": True, "files": [{"path": "a.py", "sha256": sha("a = 1\n"), "size": 6}]})
    c = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 0, "indexingStatus": {}}
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "indexing"


def test_a_failed_file_leaves_the_repository_ready_with_a_note(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    c = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 4, "indexingStatus": {"COMPLETED": 3, "FAILED": 1}}
    st = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert st["state"] == "ready" and st["indexing"]["failed"] == 1
    assert "1 file" in st["note"]
    # The list, which clients poll, says the same.
    listed = world.c.get("/api/v1/local-repos").json()
    assert [(r["state"], r.get("note")) for r in listed["repos"]] == [("ready", st["note"])]
    world.stats["data"]["stats"] = {"total": 4, "indexingStatus": {"COMPLETED": 4}}
    world.graph.get_documents_paginated.reset_mock()
    st = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert st["state"] == "ready" and "failedFiles" not in st and "note" not in st
    world.graph.get_documents_paginated.assert_not_awaited()  # nothing failed: no read
    world.stats["data"]["stats"] = {"total": 4, "indexingStatus": {"COMPLETED": 3, "FAILED": 1}}
    world.stats["data"]["stats"] = {"total": 2, "indexingStatus": {"FAILED": 2}}
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "failed"


def test_a_repository_with_failed_files_names_them_with_their_stored_reasons(world) -> None:
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    c = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 4, "indexingStatus": {"COMPLETED": 2, "FAILED": 2}}
    world.graph.get_documents_paginated.return_value = [
        {"externalRecordId": "img/broken.png", "reason": "The file could not be read."},
        {"externalRecordId": "doc.pdf", "reason": None},
        {"externalRecordId": "a%25b.py", "reason": None}]
    st = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert st["state"] == "ready" and "2 file" in st["note"]
    # Paths as pushed: the stored id's safe_name encoding is undone (a%25b.py is the file a%b.py).
    assert st["failedFiles"] == [{"path": "img/broken.png", "reason": "The file could not be read."}, {"path": "doc.pdf", "reason": None},
                                 {"path": "a%b.py", "reason": None}]
    args, kwargs = world.graph.get_documents_paginated.await_args
    assert args == ("records",) and kwargs["raise_on_error"] is True and kwargs["limit"] == local_repos.FAILED_FILES_SHOWN
    assert kwargs["filters"] == {"orgId": "org1", "connectorId": "c1", "indexingStatus": "FAILED"}
    assert kwargs["conditions"] == [Cond("isDeleted", NOT_TRUE)]  # a soft-deleted failure is not in indexing.failed either
    # The list and a push's answer are polled: they keep the count and leave the read to this GET.
    world.graph.get_documents_paginated.reset_mock()
    listed = world.c.get("/api/v1/local-repos").json()
    assert world.graph.get_documents_paginated.await_count == 0
    assert all("failedFiles" not in r for r in listed["repos"])


def test_failed_files_that_cannot_be_read_are_a_503_never_an_empty_list(world) -> None:
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    c = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 4, "indexingStatus": {"COMPLETED": 3, "FAILED": 1}}
    world.graph.get_documents_paginated.side_effect = RuntimeError("bolt://db-host:7687 MATCH (r:Record) secret")
    r = world.c.get(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 503 and "db-host" not in r.text


def _assert_graph_unavailable(r) -> None:
    """The one refusal for a graph read that could not be answered: 503, `Retry-After`, and the `detail.reasonCode` body the API documents."""
    assert r.status_code == 503, r.text
    assert r.headers["Retry-After"] == "5"
    assert r.json()["detail"]["reasonCode"] == "graph_unavailable" and r.json()["detail"]["message"]


def test_the_503_of_a_graph_read_has_the_one_refusal_shape_and_retry_after_whichever_read_failed(world, monkeypatch) -> None:
    """GET /local-repos/{repoKey} answers 503 for a repository's connector and for its failed files with the same body and header."""
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    c = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 4, "indexingStatus": {"COMPLETED": 3, "FAILED": 1}}
    world.graph.get_documents_paginated.side_effect = RuntimeError("bolt://db-host:7687 MATCH (r:Record) secret")
    failed_files = world.c.get(f"/api/v1/local-repos/{KEY}")
    _assert_graph_unavailable(failed_files)
    assert "db-host" not in failed_files.text
    world.graph.get_documents_paginated.side_effect = None
    monkeypatch.setattr(world.registry, "get_connector_instance", AsyncMock(return_value=None))
    monkeypatch.setattr(world.graph, "get_document", AsyncMock(side_effect=RuntimeError("graph down")))
    _assert_graph_unavailable(world.c.get(f"/api/v1/local-repos/{KEY}"))
    _assert_graph_unavailable(world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}))


def test_the_openapi_503_of_a_repository_read_names_the_refusal_every_cause_sends() -> None:
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parents[6] / "backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml").read_text()
    enum = re.search(r"reasonCode:\n\s+type: string\n\s+enum: \[([^\]]*)\]", text[text.index("    LocalRepoRefusal:"):]).group(1)
    for code in ("repository_busy", "state_newer_release", "graph_unavailable"):
        assert code in enum, f"{code} is a reasonCode the API sends, so the refusal schema lists it"
    assert "`graph_unavailable`" in text, "the 503 description names every cause"


@pytest.mark.parametrize("name", ["<img src=x onerror=alert(1)>", "a>b", "<script>"])
def test_a_repository_name_with_markup_is_refused(world, name):
    # The sanitiser is skipped for this API (file text must arrive byte for byte), so the name, which is shown in lists, is checked here.
    assert world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": name}).status_code == 422


def test_oversized_batches_are_413(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    many = {f"f{i}.py": "x" for i in range(101)}
    assert put_files(world, **many).status_code == 413
    assert put_files(world, **{"a.py": "x" * (3 * 1024 * 1024), "b.py": "y" * (3 * 1024 * 1024)}).status_code == 413  # several files over the batching advice
    assert put_files(world, **{"big.py": "x" * (4 * 1024 * 1024 + 1)}).status_code == 200  # one file may exceed it (up to its reader's limit)


def test_a_repo_is_invisible_to_another_user_and_the_same_key_is_their_own_empty_repo(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"secret.py": "TOKEN = 1\n"})
    bob = {"x-test-user": "u2"}
    for call in (lambda: world.c.get(f"/api/v1/local-repos/{KEY}", headers=bob),
                 lambda: world.c.post(f"/api/v1/local-repos/{KEY}/commit", headers=bob),
                 lambda: world.c.delete(f"/api/v1/local-repos/{KEY}", headers=bob),
                 lambda: world.c.post(f"/api/v1/local-repos/{KEY}/manifest", headers=bob, json={"complete": True})):
        assert call().status_code == 404
    assert world.c.get("/api/v1/local-repos", headers=bob).json() == {"repos": []}
    reg = world.c.put(f"/api/v1/local-repos/{KEY}", headers=bob, json={"name": "mine"})
    assert reg.status_code == 201 and reg.json()["files"] == 0 and reg.json()["connectorId"] != world.c.get(f"/api/v1/local-repos/{KEY}").json()["connectorId"]
    assert [r["repoKey"] for r in world.c.get("/api/v1/local-repos").json()["repos"]] == [KEY]
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["files"] == 1  # alice's repo is untouched by bob's register


def test_scopes(world):
    read = {"x-test-scopes": "code:read"}
    write = {"x-test-scopes": "code:write"}
    other = {"x-test-scopes": "kb:read,connector:write"}
    assert world.c.put(f"/api/v1/local-repos/{KEY}", headers=other, json={"name": "x"}).status_code == 403
    assert world.c.put(f"/api/v1/local-repos/{KEY}", headers=read, json={"name": "x"}).status_code == 403
    assert world.c.put(f"/api/v1/local-repos/{KEY}", headers=write, json={"name": "x"}).status_code == 201
    assert world.c.get(f"/api/v1/local-repos/{KEY}", headers=read).status_code == 200
    assert world.c.get(f"/api/v1/local-repos/{KEY}", headers=other).status_code == 403
    assert world.c.post(f"/api/v1/local-repos/{KEY}/commit", headers=read).status_code == 403
    assert world.c.delete(f"/api/v1/local-repos/{KEY}", headers=read).status_code == 403


def test_delete_removes_the_connector_and_the_mirror(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"a.py": "a\n"})
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202 and r.json() == {"repoKey": KEY, "state": "deleting"}
    local_repos.delete_connector_instance.assert_awaited_once()
    assert world.c.get(f"/api/v1/local-repos/{KEY}").status_code == 404


def test_a_register_that_could_not_turn_the_connector_on_is_finished_by_the_next_one(world):
    world.toggle.side_effect = RuntimeError("connection test failed")
    with pytest.raises(RuntimeError):
        world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert len(world.created) == 1 and world.registry.instances["c1"]["isActive"] is False
    world.toggle.side_effect = lambda connector_id, request, graph: world.registry.instances[connector_id].update(isActive=True)
    again = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert again.status_code == 200 and len(world.created) == 1 and world.registry.instances["c1"]["isActive"] is True


def test_not_ready_while_code_pushed_after_the_last_graph_build_has_no_build_yet(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"a.py": "a = 1\n", "notes.md": "# n\n"})
    commit = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=commit["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=commit["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 2, "indexingStatus": {"COMPLETED": 2}}
    world.built.at = 1                                                  # the graph was built before the push
    s = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert s["state"] == "indexing" and s["codeGraph"] == "stale"
    world.ask_build.assert_awaited_once_with(world.graph, "org1", "u1", "c1")  # the build no record asked for is asked for here
    world.built.at = 10**15                                             # a build finished afterwards
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "ready"


def test_a_push_of_documents_only_does_not_wait_for_a_graph_build(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"notes.md": "# n\n"})
    commit = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=commit["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=commit["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 1, "indexingStatus": {"COMPLETED": 1}}
    world.built.at = 1
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "ready"


def test_status_counts_what_was_left_out_altogether_by_reason(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    c = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={"excluded": {"ignored_folder": 3, "binary": 1}}).json()
    store.Repo("org1", "u1", KEY).save_meta(excludedFiles={"api/x_pb2.py": "generated", "gen/y.py": "generated"})
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 4, "indexingStatus": {"COMPLETED": 4}}
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["indexing"]["excluded"] == {"ignored_folder": 3, "binary": 1, "generated": 2}
    assert world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={"excluded": {"x": 1}, "path": "/etc"}).status_code == 422


def _set_graph(monkeypatch, repos, state=None, fail=False):
    """The code-graph module's own answers, for the route's `_graph_status` (the `world` fixture replaces that function wholesale)."""
    from app.agents.actions.code_graph import repos as repos_mod
    from app.modules.code_graph import build_state

    async def listing(graph, org_id, user_id):
        if fail:
            raise RuntimeError("graph store down")
        return repos

    class Store:
        def __init__(self, graph) -> None:
            pass

        async def read(self, org_id, group_id):
            return state

    monkeypatch.setattr(repos_mod, "list_code_repos", listing)
    monkeypatch.setattr(build_state, "BuildStateStore", Store)


async def test_the_graph_status_reads_this_connectors_repository_from_the_code_repo_list(monkeypatch):
    from app.agents.actions.code_graph.repos import CodeRepo
    from app.modules.code_graph.build_state import BuildState

    real = local_repos.__dict__["_graph_status"]
    mine = CodeRepo(name="shop", connector_id="c1", connector_name="Local Repository", group_id="g1")
    other = CodeRepo(name="other", connector_id="c9", connector_name="Local Repository", group_id="g9")
    _set_graph(monkeypatch, [other])
    assert await real(None, "org1", "u1", "c1") == ("no_code", None)  # nothing of this connector holds a readable code file
    ready = BuildState(last_build=123, pending=False, requested_at=None, build_version=EDGE_RULES_VERSION)
    _set_graph(monkeypatch, [other, mine], ready)
    assert await real(None, "org1", "u1", "c1") == ("ready", 123)
    _set_graph(monkeypatch, [mine], BuildState(last_build=123, pending=True, requested_at=124))
    assert (await real(None, "org1", "u1", "c1"))[0] == "stale"
    # A later build that found nothing new kept the watermark at 123; the status counts the code as seen up to its start.
    _set_graph(monkeypatch, [mine], BuildState(
        last_build=123, pending=False, requested_at=None, last_check=456, build_version=EDGE_RULES_VERSION
    ))
    assert await real(None, "org1", "u1", "c1") == ("ready", 456)


async def test_an_owed_build_is_marked_on_this_connectors_repository_and_a_failure_is_only_logged(monkeypatch):
    """A commit whose code change the sync wrote no record for (bytes it already held) is owed a build no record asks for: the
    status read marks it, so the reconciler starts it, instead of the repository reading "stale" for good."""
    from app.agents.actions.code_graph import repos as repos_mod
    from app.agents.actions.code_graph.repos import CodeRepo
    from app.modules.code_graph import build_state

    marked = []
    stored = SimpleNamespace(state=None)

    class Store:
        def __init__(self, graph) -> None:
            pass

        async def read(self, org_id, group_id):
            return stored.state

        async def mark_requested(self, org_id, connector_id, group_id, now_ms):
            marked.append((org_id, connector_id, group_id))

    async def listing(graph, org_id, user_id):
        return [CodeRepo(name="other", connector_id="c9", connector_name="Local Repository", group_id="g9"),
                CodeRepo(name="shop", connector_id="c1", connector_name="Local Repository", group_id="g1")]

    monkeypatch.setattr(repos_mod, "list_code_repos", listing)
    monkeypatch.setattr(build_state, "BuildStateStore", Store)
    await local_repos._ask_for_owed_build(None, "org1", "u1", "c1")
    assert marked == [("org1", "c1", "g1")]
    # Owed already, fresh or past the window: a new mark on every poll would keep the reconciler (due only past the window) from claiming it.
    from app.modules.code_graph.build_state import BuildState, is_due
    now = local_repos.get_epoch_timestamp_in_ms()
    stored.state = BuildState(last_build=1, pending=True, requested_at=now)
    await local_repos._ask_for_owed_build(None, "org1", "u1", "c1")
    assert len(marked) == 1
    stored.state = BuildState(last_build=1, pending=True, requested_at=now - 10 * 60_000)
    await local_repos._ask_for_owed_build(None, "org1", "u1", "c1")
    assert len(marked) == 1 and is_due(stored.state, local_repos.get_epoch_timestamp_in_ms())

    async def down(graph, org_id, user_id):
        raise RuntimeError("graph store down")

    monkeypatch.setattr(repos_mod, "list_code_repos", down)
    await local_repos._ask_for_owed_build(None, "org1", "u1", "c1")  # logged, not raised: the status still answers
    assert marked == [("org1", "c1", "g1")]


async def test_a_graph_status_that_cannot_be_read_is_unknown_and_never_reported_as_ready(monkeypatch):
    real = local_repos.__dict__["_graph_status"]
    _set_graph(monkeypatch, [], fail=True)
    assert await real(None, "org1", "u1", "c1") == ("unknown", None)


def test_ready_waits_while_the_code_graph_status_is_unknown(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"a.py": "x = 1\n"})
    commit = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=commit["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=commit["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 1, "indexingStatus": {"COMPLETED": 1}}
    monkeypatch.setattr(local_repos, "_graph_status", AsyncMock(return_value=("unknown", None)))
    status = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert status["state"] == "indexing" and status["codeGraph"] == "unknown"


def _synced(world, total=1):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"a.py": "x = 1\n"})
    commit = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=commit["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=commit["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": total, "indexingStatus": {"COMPLETED": total}}


@pytest.mark.parametrize("state", ["never_built", "building", "waiting_on_indexing", "unknown", "stale"])
def test_with_the_code_graph_kill_switch_off_no_graph_state_holds_a_repository_back(world, monkeypatch, state):
    _synced(world)
    monkeypatch.setattr(world.graph_module, "_graph_status", AsyncMock(return_value=(state, None)))
    monkeypatch.setattr(local_repos, "CODE_GRAPH_ENABLED", False)
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "ready"
    monkeypatch.setattr(local_repos, "CODE_GRAPH_ENABLED", True)
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "indexing"  # and with it on, the same graph state is waited for


def test_a_build_that_started_before_the_last_upload_does_not_cover_it_however_late_it_finished(world):
    _synced(world)
    # built_at is the build's START (the code graph's lastEdgeBuildAt): this one began at 1, before the push, and may have ended long after
    world.built.at = 1
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "indexing"
    meta = store.Repo("org1", "u1", KEY).meta()
    world.built.at = meta["codeChangedAt"] + 1  # one that started after the upload did see it
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "ready"


def test_the_repository_count_per_user_is_capped_with_a_409_and_a_known_repository_is_not_counted(world, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_REPOS_PER_USER", "2")
    assert world.c.put("/api/v1/local-repos/repo-key-aaaa", json={"name": "a"}).status_code == 201
    assert world.c.put("/api/v1/local-repos/repo-key-bbbb", json={"name": "b"}).status_code == 201
    over = world.c.put("/api/v1/local-repos/repo-key-cccc", json={"name": "c"})
    assert over.status_code == 409 and "2 repositories" in over.json()["detail"]["message"] and len(world.created) == 2
    assert world.c.put("/api/v1/local-repos/repo-key-aaaa", json={"name": "a2"}).status_code == 200  # registering one it has is no new repository
    assert world.c.put("/api/v1/local-repos/repo-key-cccc", json={"name": "c"}, headers={"x-test-user": "u2"}).status_code == 201  # their own count


def test_an_upload_past_the_per_user_byte_limit_is_a_413_that_still_stores_what_fits(world, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_USER_BYTES", "8")
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    r = put_files(world, **{"a.py": "x" * 6, "b.py": "y" * 6})
    assert r.status_code == 413 and "past 8 bytes" in r.json()["detail"]
    assert r.json()["stored"] == ["a.py"] and r.json()["rejected"] == [{"path": "b.py", "reason": "user_quota"}]


def test_a_body_over_the_limit_is_refused_whether_declared_or_streamed_and_a_small_chunked_one_is_fine(world):
    declared = world.c.put(f"/api/v1/local-repos/{KEY}", content=b"{}", headers={"content-length": str(local_repos.MAX_BODY_BYTES + 1), "content-type": "application/json"})
    assert declared.status_code == 413
    streamed = world.c.put(f"/api/v1/local-repos/{KEY}", content=iter([b'{"name":"' + b"x" * 1024, b"x" * 1024 + b'"}']), headers={"content-type": "application/json"})
    assert streamed.status_code == 422  # a small chunked body is read as usual (this one's name is over its own limit)
    assert world.created == []
    chunk = b"x" * (1024 * 1024)
    big = world.c.put(f"/api/v1/local-repos/{KEY}", content=iter([b'{"name":"' + chunk * 11]), headers={"content-type": "application/json"})
    assert big.status_code == 413  # no Content-Length to go by: the bytes that arrive are counted
    assert world.created == []


def test_the_deleted_list_of_a_manifest_has_a_count_cap(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_FILES", "5")
    from app.connectors.sources.local_repo import store as store_mod

    monkeypatch.setitem(store_mod.DEFAULT_LIMITS, "maxManifestEntries", 3)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": [], "complete": False, "deleted": [f"p{i}.py" for i in range(4)]})
    assert r.status_code == 413
    assert world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": [], "complete": False, "deleted": ["p1.py"]}).status_code == 200


@pytest.mark.parametrize("name", ["a‮b", "⁦x⁩", "x‎", "tab\tname", "z​w"])
def test_a_repository_name_with_bidi_or_format_characters_is_refused(world, name):
    assert world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": name}).status_code == 422
    assert world.created == []


def test_a_delete_whose_files_cannot_be_removed_says_so(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    monkeypatch.setattr(store.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 500 and "could not be removed" in r.json()["detail"]


async def test_two_concurrent_registrations_cannot_both_take_the_last_repository_slot(world, monkeypatch):
    import httpx

    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_REPOS_PER_USER", "1")
    real_save = store.Repo.save_meta

    def slow_save(self, **updates):  # widens the window between the count and the repository showing up in it
        import time

        time.sleep(0.15)
        return real_save(self, **updates)

    monkeypatch.setattr(store.Repo, "save_meta", slow_save)
    local_repos._user_register_locks.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://t") as client:
        results = await asyncio.gather(
            client.put("/api/v1/local-repos/repo-key-aaaa", json={"name": "a"}),
            client.put("/api/v1/local-repos/repo-key-bbbb", json={"name": "b"}),
        )
    assert sorted(r.status_code for r in results) == [201, 409]
    assert len(world.created) == 1


def test_a_connector_lookup_that_fails_or_misses_what_exists_is_a_503_that_changes_nothing(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"a.py": "x = 1\n"})
    before = store.Repo("org1", "u1", KEY).meta()
    created = len(world.created)
    # the registry says "none" although the connector exists (what it does on a read error)
    monkeypatch.setattr(world.registry, "get_connector_instance", AsyncMock(return_value=None))
    assert world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}).status_code == 503
    assert world.c.delete(f"/api/v1/local-repos/{KEY}").status_code == 503
    assert store.Repo("org1", "u1", KEY).meta()["connectorId"] == before["connectorId"] and len(world.created) == created
    assert store.Repo("org1", "u1", KEY).exists() and store.Repo("org1", "u1", KEY).staged_bytes("a.py") is not None  # nothing was removed
    # and when the graph cannot be read either
    monkeypatch.setattr(world.graph, "get_document", AsyncMock(side_effect=RuntimeError("graph down")))
    assert world.c.get(f"/api/v1/local-repos/{KEY}").status_code == 503


def test_a_connector_that_is_really_gone_is_registered_again(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    world.registry.instances.clear()  # deleted: the registry and the graph both say none
    again = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert again.status_code == 201 and again.json()["created"] is True


async def test_a_delete_during_a_registration_leaves_the_repository_that_registration_makes(world, monkeypatch):
    """The DELETE arrives while the PUT is making its connector (the marker names none yet). It waits for the registration, or finds it done:
    it never removes the folder under it, which made the PUT answer 404 and delete its own connector."""
    import httpx

    creating, finish, held = asyncio.Event(), asyncio.Event(), threading.Event()
    real_create, real_flock = local_repos.create_connector_instance, fcntl.flock

    async def slow_create(request, graph):
        creating.set()
        await finish.wait()
        return await real_create(request, graph)

    def flock(fd, operation):
        try:
            return real_flock(fd, operation)
        except BlockingIOError:
            held.set()  # the DELETE is waiting for a lock the PUT holds
            raise

    monkeypatch.setattr(local_repos, "create_connector_instance", slow_create)
    monkeypatch.setattr(fcntl, "flock", flock)
    url = f"/api/v1/local-repos/{KEY}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://t") as client:
        put = asyncio.create_task(client.put(url, json={"name": "shop"}))
        assert await until(creating.is_set)
        delete = asyncio.create_task(client.delete(url))
        assert await until(lambda: delete.done() or held.is_set())
        finish.set()
        put, delete = await asyncio.gather(put, delete)
    assert put.status_code == 201, put.text
    assert delete.status_code == 202, delete.text
    local_repos.delete_connector_instance.assert_not_awaited()
    repo = store.Repo("org1", "u1", KEY)
    assert repo.exists() and repo.meta()["connectorId"] == put.json()["connectorId"]


def test_two_keys_that_share_a_prefix_get_two_connectors_even_under_one_folder_name(world):
    names = []
    for key in ("repo-key-0001", "repo-key-0002"):
        assert world.c.put(f"/api/v1/local-repos/{key}", json={"name": "shop"}).status_code == 201
    names = [c["instanceName"] for c in world.created]
    assert len(set(names)) == 2 and all(n.startswith("shop [") for n in names)


def test_a_repository_whose_every_file_was_left_out_on_purpose_is_ready_not_waiting_for_records_that_will_never_exist(world):
    _synced(world, total=0)
    store.Repo("org1", "u1", KEY).save_meta(excludedFiles={"a.py": "generated"})
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "ready"
    # a file that was NOT left out and has no record yet still holds it back (the stale entry for another path does not hide it)
    store.Repo("org1", "u1", KEY).save_meta(excludedFiles={"other.py": "generated"})
    assert world.c.get(f"/api/v1/local-repos/{KEY}").json()["state"] == "indexing"


def test_the_org_is_the_one_bound_for_the_request_not_a_claim_in_the_user_dict_and_an_unbound_request_is_a_401(world, tmp_path):
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}, headers={"x-test-claim-org": "evil-org"})
    assert r.status_code == 201
    assert store.Repo("org1", "u1", KEY).exists() and not store.Repo("evil-org", "u1", KEY).exists()  # the bound org decided where it went
    assert world.c.get("/api/v1/local-repos", headers={"x-test-unbound": "1"}).status_code == 401


def test_files_a_pushed_gitignore_matches_get_records_and_are_not_counted_as_left_out(world) -> None:
    from tests.unit.connectors.sources.local_folder.harness import FilterCollection, mod
    from tests.unit.connectors.sources.local_repo.test_connector import connector

    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    # tracked files the repository's own .gitignore matches (it can match itself): pushed, so indexed (the client applied the file before it pushed)
    put_files(world, **{".gitignore": ".gitignore\n*.local\n", "a.local": "x\n"})
    commit = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    sync, records = connector(key=KEY)
    records.org_id = "org1"
    with patch.object(mod, "load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection()))):
        asyncio.run(sync.run_sync())
    assert sorted(records.records) == [".gitignore", "a.local"]
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=commit["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=commit["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": 0, "indexingStatus": {}}
    status = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    # a pushed .gitignore is not applied on the server: nothing is left out for it
    assert "gitignore" not in status["indexing"].get("excluded", {})


def test_a_repository_that_holds_only_credential_files_is_ready_and_counts_them_as_left_out(world):
    from tests.unit.connectors.sources.local_folder.harness import FilterCollection, mod
    from tests.unit.connectors.sources.local_repo.test_connector import connector

    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{".env": "A=1\n"})
    commit = world.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    sync, records = connector(key=KEY)
    records.org_id = "org1"  # the org this route stored the files under
    with patch.object(mod, "load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection()))):
        asyncio.run(sync.run_sync())  # the real sync over the mirror the route wrote
    world.registry.instances["c1"].update(lastSyncStartedAtTimestamp=commit["lastCommitAt"] + 1, lastSyncFinishedAtTimestamp=commit["lastCommitAt"] + 2, lastSyncOutcome="succeeded")
    world.stats["data"]["stats"] = {"total": len(records.records), "indexingStatus": {"COMPLETED": len(records.records)}}
    status = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert status["state"] == "ready" and status["indexing"]["excluded"] == {"sensitive": 1}


@pytest.mark.parametrize("state", ["waiting_on_memory", "deferred_disk"])
def test_a_repository_whose_graph_is_waiting_for_memory_or_disk_is_not_ready(world, monkeypatch, state):
    """No graph exists yet and one will be built when the host has room: the repo must not read ready."""
    _synced(world)
    monkeypatch.setattr(world.graph_module, "_graph_status", AsyncMock(return_value=(state, None)))
    body = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert body["state"] == "indexing" and body["codeGraph"] == state


def test_a_repository_whose_graph_is_partial_is_ready_with_a_note_that_says_so(world, monkeypatch):
    _synced(world)
    monkeypatch.setattr(world.graph_module, "_graph_status", AsyncMock(return_value=("partial", 5)))
    body = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert body["state"] == "ready" and body["codeGraph"] == "partial" and "graph" in body["note"].lower()


def test_a_partial_graph_is_still_asked_for_the_build_a_later_code_only_commit_owes(world, monkeypatch):
    """A commit whose code the sync wrote no record for owes a build no record asks for, partial graph or not."""
    _synced(world)
    built = SimpleNamespace(at=1)
    monkeypatch.setattr(world.graph_module, "_graph_status", AsyncMock(side_effect=lambda *a: ("partial", built.at)))
    body = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert body["state"] == "ready" and body["codeGraph"] == "partial"
    world.ask_build.assert_awaited_once_with(world.graph, "org1", "u1", "c1")
    built.at = 10**15
    world.c.get(f"/api/v1/local-repos/{KEY}")
    world.ask_build.assert_awaited_once()


def test_a_resumable_manifest_page_reports_how_much_it_judged_and_a_plain_one_is_judged_whole(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    files = [{"path": f"src/f{i}.py", "sha256": sha(f"{i}\n"), "size": 2} for i in range(5)]
    plain = world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": files}).json()
    assert plain["processed"] == 5 and plain["deletedProcessed"] == 0 and len(plain["upload"]) == 5
    monkeypatch.setattr(store, "_DEADLINE_EVERY", 1)
    monkeypatch.setattr(local_repos, "CALL_BUDGET_SECONDS", -1.0)  # already over budget at the first look
    cut = world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": files, "resumable": True}).json()
    assert cut["processed"] == 0  # the client sends the same page again
    whole = world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": files}).json()  # a client that did not ask is not cut short
    assert whole["processed"] == 5
    complete = world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": files, "complete": True, "resumable": True}).json()
    assert complete["processed"] == 5


def test_the_deadline_is_the_arrival_time_plus_the_budget_not_the_time_the_handler_started(world, monkeypatch):
    from types import SimpleNamespace

    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    seen = {}
    real = store.Repo.diff
    clock = iter([100.0])  # the first reading is the body-limit middleware's, at arrival; every later one is much later

    def spy(self, files, complete, deleted, *, deadline=None):
        seen["deadline"] = deadline
        return real(self, files, complete, deleted, deadline=deadline)

    monkeypatch.setattr(store.Repo, "diff", spy)
    monkeypatch.setattr(local_repos, "CALL_BUDGET_SECONDS", 60.0)
    monkeypatch.setattr(local_repos, "time", SimpleNamespace(monotonic=lambda: next(clock, 9999.0)))
    world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": [], "resumable": True})
    assert seen["deadline"] == 160.0


def test_the_call_budget_runs_from_the_arrival_of_the_request(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    seen = {}
    real = store.Repo.diff

    def spy(self, files, complete, deleted, *, deadline=None):
        seen["deadline"] = deadline
        return real(self, files, complete, deleted, deadline=deadline)

    monkeypatch.setattr(store.Repo, "diff", spy)
    monkeypatch.setattr(local_repos, "CALL_BUDGET_SECONDS", 60.0)
    before = local_repos.time.monotonic()
    world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": [], "resumable": True})
    assert before + 60.0 <= seen["deadline"] <= local_repos.time.monotonic() + 60.0  # not the far future a stale clock would give


def test_a_commit_that_outlasts_its_wait_answers_202_with_an_epoch_and_the_legacy_state_stays_syncing_until_it_is_published(world, monkeypatch):
    import threading

    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    files = {"a.py": "a = 1\n"}
    world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"complete": True, "files": [{"path": p, "sha256": sha(t), "size": len(t)} for p, t in files.items()]})
    world.c.put(f"/api/v1/local-repos/{KEY}/files", json={"files": [{"path": p, "sha256": sha(t), "content": t} for p, t in files.items()]})
    inside, release = threading.Event(), threading.Event()
    real = store.Repo._build_generation

    def slow(self, db, progress=None):
        inside.set()
        assert release.wait(30)
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", slow)
    monkeypatch.setattr(local_repos, "COMMIT_WAIT_SECONDS", 0.05)
    reply = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={})
    assert reply.status_code == 202
    body = reply.json()
    assert body["commit"]["epoch"] == 1 and body["commit"]["committedEpoch"] == 0
    assert body["state"] == "syncing"  # never ready or stuck while the build runs: an old client keeps polling this field
    assert inside.wait(10)
    polled = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert polled["state"] == "syncing" and polled["commit"]["state"] == "building"
    release.set()
    store.Repo("org1", "u1", KEY).wait_commit(1, 30)
    after = world.c.get(f"/api/v1/local-repos/{KEY}").json()
    assert after["commit"]["committedEpoch"] == 1 and after["generation"] == 1


def test_each_413_says_which_limit_it_is(world, monkeypatch):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    monkeypatch.setitem(store.DEFAULT_LIMITS, "maxManifestEntries", 2)
    many = world.c.post(f"/api/v1/local-repos/{KEY}/manifest", json={"files": [{"path": f"f{i}.py", "sha256": sha(str(i)), "size": 1} for i in range(3)]})
    assert many.status_code == 413 and many.json()["detail"]["reasonCode"] == "too_many_entries" and many.json()["detail"]["limit"] == 2
    batch = [{"path": f"f{i}.py", "content": "x" * 10, "sha256": sha("x" * 10)} for i in range(2)]
    monkeypatch.setitem(store.DEFAULT_LIMITS, "maxBatchBytes", 5)
    too_big = world.c.put(f"/api/v1/local-repos/{KEY}/files", json={"files": batch})
    assert too_big.status_code == 413 and too_big.json()["detail"]["reasonCode"] == "batch_too_large"
    one = world.c.put(f"/api/v1/local-repos/{KEY}/files", json={"files": batch[:1]})  # one file may exceed the batching advice
    assert one.status_code == 200 and one.json()["stored"] == ["f0.py"]
    huge = world.c.put(f"/api/v1/local-repos/{KEY}/files", content=b'{"files":[{"path":"a","content":"' + b"x" * (store.MAX_BODY_BYTES + 10) + b'"}]}', headers={"content-type": "application/json"})
    assert huge.status_code == 413 and huge.json()["detail"]["reasonCode"] == "body_too_large" and huge.json()["detail"]["maxBodyBytes"] == store.MAX_BODY_BYTES


def test_the_registration_reply_gives_the_client_what_it_needs_to_size_its_calls(world):
    reply = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}).json()
    limits = reply["limits"]
    assert limits["maxBodyBytes"] == store.MAX_BODY_BYTES and limits["maxPathBytes"] == store.MAX_PATH_BYTES
    assert limits["manifestPageSize"] >= 1 and "budget" in reply


def test_a_busy_repository_is_a_503_and_a_full_disk_a_507_each_with_its_code(world, monkeypatch):
    import errno

    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    body = {"files": [{"path": "a.py", "sha256": sha("a\n"), "content": "a\n"}]}

    def busy(self, files):
        raise store.StoreError("repository_busy")

    monkeypatch.setattr(store.Repo, "store", busy)
    reply = world.c.put(f"/api/v1/local-repos/{KEY}/files", json=body)
    assert reply.status_code == 503 and reply.headers["retry-after"] == "5" and reply.json()["detail"]["reasonCode"] == "repository_busy"

    def full(self, files):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store.Repo, "store", full)
    reply = world.c.put(f"/api/v1/local-repos/{KEY}/files", json=body)
    assert reply.status_code == 507 and reply.json()["detail"]["reasonCode"] == "disk_full"


def test_the_commit_route_asks_to_be_told_when_a_long_build_publishes_and_then_starts_the_sync(world, monkeypatch):
    import asyncio
    import threading

    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    seen = []
    real = store.Repo.request_commit

    def spy(self, on_published=None, **kw):
        seen.append(on_published)
        return real(self, on_published, **kw)

    monkeypatch.setattr(store.Repo, "request_commit", spy)
    world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={})
    assert len(seen) == 1 and callable(seen[0])  # without the callback, a build longer than the wait starts no sync until a status poll
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        before = len(world.submitted)
        repo = store.Repo("org1", "u1", KEY)
        once = local_repos._Kick()
        local_repos._kick_when_published("org1", world.graph, repo, loop, once)()  # what the build's thread runs once it has published
        assert len(world.submitted) == before + 1 and world.submitted[-1].connector_id == repo.meta()["connectorId"]
        assert repo.meta()["kickedAt"] > 0
        local_repos._kick_when_published("org1", world.graph, repo, loop, once)()  # the same request: not asked twice
        assert len(world.submitted) == before + 1
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)


# ---- a repository whose stored state cannot be read: one refusal on every route, the others still listed, and it can be deleted ----------------
def _damage(world, key: str, table: str) -> None:
    import sqlite3

    from app.connectors.sources.local_repo import store as store_mod

    db = store_mod.Repo("org1", "u1", key).dir / "manifest.db"
    con = sqlite3.connect(db)
    for name in [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]:
        con.execute(f"DROP TRIGGER {name}")
    con.execute(f"DROP TABLE {table}")
    con.commit()
    con.close()


def _pushed(world, key: str) -> None:
    world.c.put(f"/api/v1/local-repos/{key}", json={"name": "shop"})
    world.c.put(f"/api/v1/local-repos/{key}/files", json={"files": [{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}]})
    world.c.post(f"/api/v1/local-repos/{key}/commit")


@pytest.mark.parametrize("table", ["meta", "files"])
@pytest.mark.parametrize("call", ["status", "register", "manifest", "files", "commit"])
def test_every_route_refuses_a_repository_that_lost_a_state_table_with_one_409(world, table, call):
    _pushed(world, KEY)
    _damage(world, KEY, table)
    base = f"/api/v1/local-repos/{KEY}"
    r = {
        "status": lambda: world.c.get(base),
        "register": lambda: world.c.put(base, json={"name": "shop"}),
        "manifest": lambda: world.c.post(f"{base}/manifest", json={"complete": True, "files": [{"path": "b.py", "sha256": sha("b\n"), "size": 2}]}),
        "files": lambda: world.c.put(f"{base}/files", json={"files": [{"path": "b.py", "sha256": sha("b\n"), "content": "b\n"}]}),
        "commit": lambda: world.c.post(f"{base}/commit"),
    }[call]()
    assert r.status_code == 409, r.text
    assert r.json()["error"]["reasonCode"] == "state_unreadable" and r.json()["detail"]["reasonCode"] == "state_unreadable"


@pytest.mark.parametrize("call", ["status", "register", "files", "commit"])
def test_every_route_refuses_a_repository_whose_manifest_is_not_a_database_with_one_409(world, call):
    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    db = store_mod.Repo("org1", "u1", KEY).dir / "manifest.db"
    db.write_bytes(b"this is not a database" * 400)
    for suffix in ("-wal", "-shm"):
        (db.parent / f"manifest.db{suffix}").unlink(missing_ok=True)
    base = f"/api/v1/local-repos/{KEY}"
    r = {
        "status": lambda: world.c.get(base),
        "register": lambda: world.c.put(base, json={"name": "shop"}),
        "files": lambda: world.c.put(f"{base}/files", json={"files": [{"path": "b.py", "sha256": sha("b\n"), "content": "b\n"}]}),
        "commit": lambda: world.c.post(f"{base}/commit"),
    }[call]()
    assert r.status_code == 409, r.text  # a raw sqlite3.DatabaseError would be a 500
    assert r.json()["detail"]["reasonCode"] == "state_unreadable"


def _junk_manifest(key: str) -> None:
    from app.connectors.sources.local_repo import store as store_mod

    db = store_mod.Repo("org1", "u1", key).dir / "manifest.db"
    db.write_bytes(b"this is not a database" * 400)
    for suffix in ("-wal", "-shm"):
        (db.parent / f"manifest.db{suffix}").unlink(missing_ok=True)


def test_a_repository_whose_manifest_is_not_a_database_can_be_deleted(world):
    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    _junk_manifest(KEY)
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202, r.text  # the answer for a damaged repository says to delete it: that has to work
    assert not store_mod.Repo("org1", "u1", KEY).dir.exists()


def test_a_connection_limit_does_not_let_one_damaged_repository_hide_the_others(world, monkeypatch):
    other = "repo-key-0002"
    _pushed(world, KEY)
    _pushed(world, other)
    _junk_manifest(KEY)
    monkeypatch.setattr(local_repos, "_connectors_in_limit", AsyncMock(return_value=frozenset(world.registry.instances)))
    r = world.c.get("/api/v1/local-repos")
    assert r.status_code == 200, r.text
    by_key = {x["repoKey"]: x for x in r.json()["repos"]}
    assert by_key[KEY]["state"] == "unreadable" and by_key[other].get("name") == "shop"


@pytest.mark.parametrize(("error", "answer"), [
    (sqlite3.DatabaseError("file is not a database"), 409),  # a damaged file: the refusal, and a line in the log
    (sqlite3.IntegrityError("UNIQUE constraint failed: files.path"), 500),  # a defect of the code: never dressed up as a damaged repository
    (sqlite3.ProgrammingError("Cannot operate on a closed database."), 500),
    (sqlite3.OperationalError("database is locked"), 500),
])
def test_only_a_file_that_is_not_a_database_is_answered_as_a_damaged_repository(caplog, error, answer):
    from fastapi import APIRouter

    router = APIRouter(route_class=local_repos._Refusing)

    @router.get("/probe")
    async def probe():
        raise error

    app = FastAPI()
    app.include_router(router)
    with caplog.at_level("ERROR"):
        r = TestClient(app, raise_server_exceptions=False).get("/probe")
    assert r.status_code == answer
    assert (answer == 409) == any(rec.levelno >= 40 and rec.name.startswith("app.api.routes") for rec in caplog.records)
    assert "file is not a database" not in caplog.text  # a driver's text stays out of the log (the failure line carries the class and the ids)


def test_a_failed_connector_read_logs_no_driver_text_and_names_the_connector_in_a_field(world, monkeypatch, caplog):
    _pushed(world, KEY)
    monkeypatch.setattr(world.registry, "get_connector_instance", AsyncMock(side_effect=RuntimeError("bolt://db-host:7687 MATCH (r:Record) secret-query")))
    with caplog.at_level("WARNING"):
        r = world.c.get(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 503
    assert "secret-query" not in caplog.text and "db-host" not in caplog.text


def test_a_damaged_manifest_logs_neither_its_directory_nor_the_driver_text(tmp_path, monkeypatch, caplog):
    from app.connectors.sources.local_repo import store as store_mod

    monkeypatch.setenv(store_mod.BASE_ENV, str(tmp_path))
    repo = store_mod.Repo("org-secret", "user-secret", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="x")
    repo._db(create=True)
    (repo.dir / "manifest.db").write_bytes(b"this is not a database" * 400)
    for suffix in ("-wal", "-shm"):
        (repo.dir / f"manifest.db{suffix}").unlink(missing_ok=True)
    with caplog.at_level("ERROR"), pytest.raises(store_mod.StoreError):
        store_mod.Repo("org-secret", "user-secret", "repo-key-0001", base=tmp_path).meta()
    assert "file is not a database" not in caplog.text and "org-secret" not in caplog.text and "user-secret" not in caplog.text


def test_the_list_marks_a_damaged_repository_and_still_lists_the_others(world):
    other = "repo-key-0002"
    _pushed(world, KEY)
    _pushed(world, other)
    _damage(world, KEY, "meta")
    r = world.c.get("/api/v1/local-repos")
    assert r.status_code == 200, r.text
    by_key = {x["repoKey"]: x for x in r.json()["repos"]}
    assert by_key[KEY]["state"] == "unreadable" and by_key[KEY]["reasonCode"] == "state_unreadable"
    assert by_key[other].get("name") == "shop"


def test_a_folder_left_by_a_failed_removal_is_not_a_repository_to_any_route_and_the_next_delete_removes_it(world, monkeypatch):
    from app.connectors.sources.local_repo import store as store_mod

    other = "repo-key-0002"
    _pushed(world, KEY)
    _pushed(world, other)
    repo = store_mod.Repo("org1", "u1", KEY)
    real = store_mod.shutil.rmtree
    monkeypatch.setattr(store_mod.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(store_mod.StoreError):
        repo.destroy()  # takes the marker, then cannot remove the folder
    monkeypatch.setattr(store_mod.shutil, "rmtree", real)
    assert repo.dir.is_dir() and not (repo.dir / "repo.json").exists()
    base = f"/api/v1/local-repos/{KEY}"
    assert world.c.get(base).status_code == 404  # not a repository: no state of the files that are still there is served
    assert world.c.post(f"{base}/commit").status_code == 404
    assert world.c.put(f"{base}/files", json={"files": [{"path": "b.py", "sha256": sha("b\n"), "content": "b\n"}]}).status_code == 404
    listed = world.c.get("/api/v1/local-repos").json()["repos"]
    assert [x["repoKey"] for x in listed] == [other]  # nor listed
    r = world.c.delete(base)
    assert r.status_code == 202 and r.json() == {"repoKey": KEY, "state": "deleting"}, r.text  # and the next DELETE takes the leftover
    assert not repo.dir.exists()


def _leftover_with_a_connector(world, monkeypatch, *, status):
    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    repo = store_mod.Repo("org1", "u1", KEY)
    old_id = repo.meta()["connectorId"]
    world.registry.instances[old_id]["status"] = status
    marker = repo.dir / "marker-of-the-old-contents.txt"
    marker.write_text("old")
    real = store_mod.shutil.rmtree
    monkeypatch.setattr(store_mod.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(store_mod.StoreError):
        repo.destroy()
    monkeypatch.setattr(store_mod.shutil, "rmtree", real)
    assert repo.leftover() and marker.exists()
    return repo, old_id, marker


def test_a_put_over_the_leftover_of_a_failed_delete_removes_it_and_registers_afresh(world, monkeypatch):
    repo, old_id, marker = _leftover_with_a_connector(world, monkeypatch, status=None)
    world.registry.instances.pop(old_id)  # its connector is gone: nothing is removing the folder
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})
    assert r.status_code in (200, 201), r.text
    assert not marker.exists(), "something of the old contents survived"
    assert repo.manifest() == {} and (repo.dir / "repo.json").is_file()
    assert len(world.created) == 2  # the first registration and this one: exactly one connector for the new repository
    assert repo.meta()["connectorId"] != old_id


def test_a_put_while_its_removal_is_still_in_progress_is_a_409(world, monkeypatch):
    repo, old_id, marker = _leftover_with_a_connector(world, monkeypatch, status="DELETING")
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})
    assert r.status_code == 409 and r.json()["detail"]["reasonCode"] == "repository_deleting", r.text
    assert marker.exists() and not (repo.dir / "repo.json").exists() and len(world.created) == 1  # nothing was removed, written or made


def test_a_put_over_a_leftover_whose_connector_still_exists_is_a_409_until_that_connector_is_gone(world, monkeypatch):
    repo, old_id, marker = _leftover_with_a_connector(world, monkeypatch, status=None)  # its connector exists and is not yet DELETING: its deletion is still to come
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})
    assert r.status_code == 409 and marker.exists() and len(world.created) == 1, r.text


def test_a_put_over_a_leftover_whose_removal_fails_again_says_its_files_could_not_be_removed(world, monkeypatch):
    from app.connectors.sources.local_repo import store as store_mod

    repo, old_id, marker = _leftover_with_a_connector(world, monkeypatch, status=None)
    world.registry.instances.pop(old_id)  # its connector is gone: the PUT removes the leftover first
    monkeypatch.setattr(store_mod.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})
    assert r.status_code == 500 and "could not be removed" in r.json()["detail"], r.text  # the cause, as DELETE answers it, not a bare error
    assert marker.exists() and not (repo.dir / "repo.json").exists() and len(world.created) == 1  # nothing was registered over it


def test_a_leftover_the_put_did_not_see_is_refused_by_the_registration_as_a_repository_being_deleted(world, monkeypatch):
    """The route asks ``leftover`` before it registers; a leftover it did not see then (a removal that failed in between) is refused by ``save_meta``
    as ``removal_incomplete``, and the route answers that as the 409 of a repository being deleted, not a 500."""
    from app.connectors.sources.local_repo import store as store_mod

    repo, old_id, marker = _leftover_with_a_connector(world, monkeypatch, status=None)
    world.registry.instances.pop(old_id)
    real, looks = store_mod.Repo.leftover, []

    def leftover(self):
        looks.append(1)
        return False if len(looks) == 1 else real(self)  # the route's own look misses it

    monkeypatch.setattr(store_mod.Repo, "leftover", leftover)
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})
    assert r.status_code == 409 and r.json()["detail"]["reasonCode"] == "repository_deleting", r.text
    assert marker.exists() and not (repo.dir / "repo.json").exists() and len(world.created) == 1


def _fail_removal(monkeypatch, repo):
    from app.connectors.sources.local_repo import store as store_mod

    real = store_mod.shutil.rmtree
    monkeypatch.setattr(store_mod.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(store_mod.StoreError):
        repo.destroy()
    monkeypatch.setattr(store_mod.shutil, "rmtree", real)


def _only(repo, *keep) -> None:
    """What an ``rmtree`` that stopped once everything else was gone leaves."""
    import shutil

    for p in list(repo.dir.iterdir()):
        if p.name not in keep:
            shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()


@pytest.mark.parametrize("first_release_manifest", [False, True])
def test_a_put_over_what_a_failed_removal_left_of_files_json_alone_registers_an_empty_repository(world, monkeypatch, first_release_manifest):
    """``rmtree`` may stop with only ``files.json`` left. That is a leftover too: the PUT removes it and registers a new, empty repository (not one
    whose every call is refused as damaged), and a file list the deleted repository kept there never comes back."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    world.registry.instances.pop(repo.meta()["connectorId"])  # its connector is gone: nothing is removing the folder
    _fail_removal(monkeypatch, repo)
    _only(repo, "files.json")
    if first_release_manifest:
        (repo.dir / "files.json").write_text('{"old.py": ["' + sha("old\n") + '", 4]}')  # what the first release kept in place of the database
    assert repo.leftover()
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})
    assert r.status_code == 201 and r.json()["files"] == 0, r.text
    assert repo.manifest() == {} and world.c.get(f"/api/v1/local-repos/{KEY}").status_code == 200
    assert len(world.created) == 2  # the first registration and this one


@pytest.mark.parametrize("connector_exists", [True, False])
def test_a_put_over_what_a_failed_removal_left_of_its_removing_file_alone_reads_it(world, monkeypatch, connector_exists):
    """Only ``.removing`` (and a lock file) left: still a leftover, so the PUT reads which connector was removing it. While that connector exists
    the PUT is a 409; once it is gone the PUT registers afresh and the old ``.removing`` does not survive into the new repository."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    old_id = repo.meta()["connectorId"]
    if not connector_exists:
        world.registry.instances.pop(old_id)
    _fail_removal(monkeypatch, repo)
    _only(repo, ".removing", ".repo.lock")
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})
    if connector_exists:
        assert r.status_code == 409 and r.json()["detail"]["reasonCode"] == "repository_deleting", r.text
        assert (repo.dir / ".removing").exists() and len(world.created) == 1
    else:
        assert r.status_code == 201, r.text
        assert not (repo.dir / ".removing").exists() and len(world.created) == 2


@pytest.mark.parametrize(("call", "hook"), [
    ("status", "_instance"), ("list", "_instance"), ("register", "_instance"), ("register", "transport_limits"), ("register", "budget"),
])
def test_a_removal_that_lands_during_a_status_read_is_a_404_not_a_500(world, monkeypatch, call, hook):
    """A DELETE takes the marker first and the database goes last, so a status read that is past its first look meets a removed repository at its
    next store read: every one of those reads answers it as removed (404; the list leaves the repository out), whichever comes first."""
    _synced(world)
    repo = store.Repo("org1", "u1", KEY)
    looks = []

    def take_the_marker():
        looks.append(1)
        if call != "register" or hook != "_instance" or len(looks) == 2:  # the register route asks for the connector once before its status read
            (repo.dir / "repo.json").unlink(missing_ok=True)

    if hook == "_instance":
        real = local_repos._instance

        async def hooked(request, connector_id):
            take_the_marker()
            return await real(request, connector_id)

        monkeypatch.setattr(local_repos, "_instance", hooked)
    else:
        real = getattr(store.Repo, hook)

        def hooked(self, *args, **kwargs):
            take_the_marker()
            return real(self, *args, **kwargs)

        monkeypatch.setattr(store.Repo, hook, hooked)
    if call == "status":
        r = world.c.get(f"/api/v1/local-repos/{KEY}")
        assert r.status_code == 404, r.text
    elif call == "list":
        r = world.c.get("/api/v1/local-repos")
        assert r.status_code == 200 and r.json()["repos"] == [], r.text
    else:
        r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
        assert r.status_code == 404, r.text
    assert looks


def test_a_delete_of_a_leftover_whose_removal_fails_again_says_its_files_could_not_be_removed(world, monkeypatch):
    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    _fail_removal(monkeypatch, repo)
    monkeypatch.setattr(store_mod.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 500 and "could not be removed" in r.json()["detail"], r.text


def _before_the_removal(monkeypatch, hook) -> None:
    """Run ``hook`` when the DELETE calls for the removal: after its own looks, before the removal takes any lock."""
    real = store.remove_under_registration_lock

    async def removal(repo, fn, *args, **kwargs):
        await asyncio.to_thread(hook)
        return await real(repo, fn, *args, **kwargs)

    monkeypatch.setattr(store, "remove_under_registration_lock", removal)


@pytest.mark.parametrize("second_sees", ["no-marker-at-its-look", "marker-gone-at-its-read"])
def test_a_second_delete_leaves_a_repository_registered_again_while_it_waited(world, monkeypatch, second_sees):
    """Two DELETEs of a key: the second meets the first one's removal (no marker), and waits for the repository lock. If the key is registered,
    pushed and committed again before it gets the lock, what stands there is a repository, not a leftover: it is left alone."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    url = f"/api/v1/local-repos/{KEY}"
    real_destroy, real_meta = store.Repo.destroy, store.Repo.meta
    new = []

    def the_first_delete_ends_and_the_key_is_registered_again():
        if new:
            return
        new.append(None)
        world.registry.instances.pop("c1", None)
        monkeypatch.setattr(store.Repo, "meta", real_meta)
        real_destroy(store.Repo("org1", "u1", KEY))
        assert world.c.put(url, json={"name": "new"}).status_code == 201
        put_files(world, **{"new.py": "n\n"})
        world.c.post(f"{url}/commit")
        new[0] = store.Repo("org1", "u1", KEY).meta()["connectorId"]

    _before_the_removal(monkeypatch, the_first_delete_ends_and_the_key_is_registered_again)
    if second_sees == "no-marker-at-its-look":
        (repo.dir / "repo.json").unlink()
    else:
        def marker_goes(self):
            (self.dir / "repo.json").unlink(missing_ok=True)
            return real_meta(self)
        monkeypatch.setattr(store.Repo, "meta", marker_goes)
    r = world.c.delete(url)
    assert r.status_code == 202 and r.json() == {"repoKey": KEY, "state": "deleting"}, r.text
    assert new[0] is not None and new[0] in world.registry.instances
    assert repo.exists() and repo.meta()["connectorId"] == new[0] and "new.py" in repo.manifest()  # the new repository, files and all
    assert local_repos.delete_connector_instance.await_count == 0


def _registered_again(world, monkeypatch, real_meta):
    """The first DELETE ends (its connector and its folder gone), and the key is registered, pushed and committed again. Returns the new connector."""
    monkeypatch.setattr(store.Repo, "meta", real_meta)
    world.registry.instances.pop("c1", None)
    store.Repo.destroy(store.Repo("org1", "u1", KEY))
    url = f"/api/v1/local-repos/{KEY}"
    assert world.c.put(url, json={"name": "new"}).status_code == 201
    assert put_files(world, **{"new.py": "n\n"}).status_code == 200
    assert world.c.post(f"{url}/commit").status_code == 202
    return store.Repo("org1", "u1", KEY).meta()["connectorId"]


def _the_marker_and_the_database_go(repo) -> None:
    for p in [repo.dir / "repo.json", *repo.dir.glob("manifest.db*")]:
        p.unlink()


def _only_removing_is_left(repo) -> None:
    (repo.dir / ".removing").write_text('{"connectorId": "c1"}')
    _only(repo, ".removing", ".repo.lock")


_NAMES_NO_CONNECTOR = {
    "the-whole-folder-gone": lambda repo: shutil.rmtree(repo.dir),
    "the-marker-and-the-database-gone": _the_marker_and_the_database_go,
    "only-removing-left": _only_removing_is_left,
}


@pytest.mark.parametrize("second_reads", [*_NAMES_NO_CONNECTOR, "a-marker-that-names-no-connector", "a-marker-that-cannot-be-read"])
def test_a_delete_that_can_name_no_connector_leaves_a_repository_registered_before_its_removal_call(world, monkeypatch, second_reads):
    """The second DELETE's read of the repository names no connector: the first removal has taken the marker and the database (or the whole
    folder), or the marker names none, or cannot be read. The key is then registered, pushed and committed again before the removal call. Whether a
    connector claims the key is decided under the repository lock, so the new repository stands, files and all, and its connector is kept."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    real_meta, real_read = store.Repo.meta, store.read_json_object
    new = []
    if second_reads in _NAMES_NO_CONNECTOR:
        def at_the_read(self):
            _NAMES_NO_CONNECTOR[second_reads](self)
            out = real_meta(self)
            new.append(_registered_again(world, monkeypatch, real_meta))
            return out

        monkeypatch.setattr(store.Repo, "meta", at_the_read)
    elif second_reads == "a-marker-that-names-no-connector":  # a PUT whose connector was not made
        repo.save_meta(connectorId=None)

        def after_the_read(self):
            out = real_meta(self)
            new.append(_registered_again(world, monkeypatch, real_meta))
            return out

        monkeypatch.setattr(store.Repo, "meta", after_the_read)
    else:
        (repo.dir / "repo.json").write_text("{not json")
        failed = []

        def read(path):
            try:
                return real_read(path)
            except store.StoreError:
                failed.append(path)
                if len(failed) == 2 and not new:  # the route's own read of the marker, after the metadata read could not use it
                    new.append(_registered_again(world, monkeypatch, real_meta))
                raise

        monkeypatch.setattr(store, "read_json_object", read)
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202 and r.json() == {"repoKey": KEY, "state": "deleting"}, r.text
    assert len(new) == 1 and new[0] in world.registry.instances
    assert repo.exists() and repo.meta()["connectorId"] == new[0] and "new.py" in repo.manifest()
    assert local_repos.delete_connector_instance.await_count == 0


def _signal_at_the_repository_lock(monkeypatch, directory):
    """An event set when a thread other than the test's own starts to take the repository lock of ``directory``: from then on that thread does
    nothing until the lock is free, however long it took to get there."""
    at_lock = threading.Event()

    def signalling(real):
        def entering(self):
            if self.key == str(directory) and threading.current_thread() is not threading.main_thread():
                at_lock.set()
            return real(self)

        return entering

    for name in ("__enter__", "enter_if_free"):
        monkeypatch.setattr(store._RepoLock, name, signalling(getattr(store._RepoLock, name)))
    return at_lock


def test_a_repository_registered_again_before_the_old_connectors_files_are_removed_starts_empty(world):
    """Its connector was deleted and the clean-up of the files is still owed: the new connector must not sync what was pushed to the old one."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    old = repo.meta()["connectorId"]
    world.registry.instances.pop(old)
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert r.status_code == 201 and r.json()["state"] == "empty" and r.json()["files"] == 0, r.text
    assert repo.meta()["connectorId"] == r.json()["connectorId"] != old and repo.file_count() == 0
    assert repo.destroy(old) is False and repo.exists()  # the old connector's clean-up, when it comes, leaves the new one


def test_a_registration_waits_for_the_old_repositorys_lock_only_within_its_own_wait(world, monkeypatch):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    old = repo.meta()["connectorId"]
    world.registry.instances.pop(old)
    monkeypatch.setattr(store, "REGISTRATION_LOCK_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 20)
    real, began = store.Repo.lock_if_free, []

    def lock_if_free(self):
        began.append(True)
        return real(self)

    monkeypatch.setattr(store.Repo, "lock_if_free", lock_if_free)
    monkeypatch.setattr(store.Repo, "file_count", lambda self: 1)  # read before the removal; it is the removal's wait that is tested
    fd = os.open(repo.dir / ".repo.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        started = time.monotonic()
        r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
        took = time.monotonic() - started
    finally:
        os.close(fd)
    assert r.status_code == 503 and r.json()["detail"]["reasonCode"] == "repository_busy", r.text
    # wall-clock-ok: its own wait is 0.3 s and the lock's is 20 s; 10 s is half of that
    assert took < 10 and len(began) > 1 and repo.meta()["connectorId"] == old


@pytest.mark.parametrize("left", ["a gone connector's repository", "a leftover"])
def test_a_registration_corrects_the_volumes_count_when_the_removal_found_the_stores_lock_busy(world, monkeypatch, left):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    base = repo.dir.parents[2]
    name = str(repo.dir.relative_to(base))
    world.registry.instances.pop(repo.meta()["connectorId"])
    if left == "a leftover":
        (repo.dir / "repo.json").unlink()
    store.budget.write_summary(base, {name: 4096})
    real, refused = store._store_lock, []

    def lock(root, wait=None):
        if wait == 0:
            refused.append(True)
            raise store.StoreError("repository_busy")
        return real(root, wait)

    monkeypatch.setattr(store, "_store_lock", lock)
    assert world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}).status_code == 201
    assert refused and store.budget.read_summary(base, store._physical_of).get(name, 0) == 0


def test_a_delete_that_can_name_no_connector_looks_for_one_only_once_it_holds_the_repository_lock(world, monkeypatch):
    """A leftover's DELETE waits for the repository lock while the key is registered again under it: the look is made under the lock, so it sees
    that registration and leaves it. (A look made before the lock would see the leftover and remove the new repository.)"""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    _fail_removal(monkeypatch, repo)
    at_lock, answers = _signal_at_the_repository_lock(monkeypatch, repo.dir), []
    second = threading.Thread(target=lambda: answers.append(world.c.delete(f"/api/v1/local-repos/{KEY}")))
    with store.Repo("org1", "u1", KEY)._lock:
        second.start()
        reached = at_lock.wait(10)
        if reached:  # a registration, as the PUT makes it: the leftover goes, then the marker naming the new connector
            assert repo.clear_leftover() is True
            repo.save_meta(name="new", connectorId="c9")
    second.join(30)
    assert reached and not second.is_alive()
    assert answers[0].status_code == 202 and answers[0].json() == {"repoKey": KEY, "state": "deleting"}, answers[0].text
    assert repo.exists() and repo.meta()["connectorId"] == "c9"


@pytest.mark.parametrize("error", [errno.EIO, errno.EACCES, errno.EMFILE], ids=["EIO", "EACCES", "EMFILE"])
def test_a_delete_whose_locked_read_of_a_new_marker_fails_leaves_the_repository_and_says_so(world, monkeypatch, error):
    """The key is registered, pushed and committed again before the removal call, and the system then fails to read the new marker under the lock
    (an I/O, permission or descriptor error). Whether a connector claims it cannot be told, so nothing is removed and the DELETE is a 500."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    real_read, real_meta = Path.read_text, store.Repo.meta
    (repo.dir / "repo.json").unlink()
    failing, new = [], []

    def read_text(self, *args, **kwargs):
        if failing and self.name == "repo.json":
            failing.clear()
            raise OSError(error, os.strerror(error))
        return real_read(self, *args, **kwargs)

    def registered_again_first():
        if new:
            return
        new.append(_registered_again(world, monkeypatch, real_meta))
        failing.append(True)

    monkeypatch.setattr(Path, "read_text", read_text)
    _before_the_removal(monkeypatch, registered_again_first)
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 500 and "could not be removed" in r.json()["detail"], r.text
    assert not failing  # the failure was met
    assert repo.exists() and repo.meta()["connectorId"] == new[0] and "new.py" in repo.manifest()
    assert new[0] in world.registry.instances and local_repos.delete_connector_instance.await_count == 0


@pytest.mark.parametrize("left", [(".repo.lock",), (".repo.lock", ".build.lock"), ()])
def test_a_delete_of_a_folder_holding_only_lock_files_or_nothing_removes_it(world, monkeypatch, left):
    """No marker and nothing a removal left but lock files, or nothing at all: no connector claims it, so the DELETE removes the folder (202)."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    _fail_removal(monkeypatch, repo)
    _only(repo)
    for name in left:
        (repo.dir / name).touch()
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202 and r.json() == {"repoKey": KEY, "state": "deleting"}, r.text
    assert not repo.dir.exists()


@pytest.fixture
def unlistable():
    """Makes a folder that cannot be listed (mode 0300), and gives its mode back after the test."""
    if os.geteuid() == 0:
        pytest.skip("root lists any folder")
    made = []

    def make(folder):
        made.append(folder)
        folder.chmod(0o300)

    yield make
    for folder in made:
        if folder.exists():
            folder.chmod(0o700)


@pytest.mark.parametrize("second_sees", ["no-marker-at-its-look", "marker-gone-at-its-read"])
def test_a_delete_of_a_folder_with_no_marker_that_cannot_be_listed_says_its_files_could_not_be_removed(world, monkeypatch, unlistable, second_sees):
    """What is in a folder that cannot be listed cannot be told, so it is not answered as removed: the DELETE is a 500, and the folder stays."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    if second_sees == "no-marker-at-its-look":
        _fail_removal(monkeypatch, repo)
        unlistable(repo.dir)
    else:
        real = store.Repo.meta

        def marker_goes(self):
            (self.dir / "repo.json").unlink(missing_ok=True)
            unlistable(self.dir)
            return real(self)

        monkeypatch.setattr(store.Repo, "meta", marker_goes)
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 500 and "could not be removed" in r.json()["detail"], r.text
    assert repo.dir.is_dir()


@pytest.mark.parametrize("listing_fails_with", ["mode-0300", "EIO"])
def test_a_put_over_a_folder_with_no_marker_that_cannot_be_listed_adopts_nothing(world, monkeypatch, request, listing_fails_with):
    """Whether a removal left the folder cannot be told: the PUT is a 500, no connector is made, and no marker is written over its contents."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    world.registry.instances.pop("c1")
    _fail_removal(monkeypatch, repo)
    if listing_fails_with == "mode-0300":
        request.getfixturevalue("unlistable")(repo.dir)
    else:
        real = Path.iterdir

        def iterdir(self):
            if self == repo.dir:
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real(self)

        monkeypatch.setattr(Path, "iterdir", iterdir)
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})
    assert r.status_code == 500 and "could not be read" in r.json()["detail"], r.text
    assert len(world.created) == 1 and not repo.exists()


def _limited(world):
    from tests.unit.api.routes.test_connection_limit_reads import LIMIT, _limited_client

    return _limited_client(world, {**LIMIT, "apps": ["c1"]})


def test_a_limited_token_whose_repository_went_between_its_look_and_its_read_gets_a_404_and_removes_nothing(world, monkeypatch):
    """No connector is named once the marker is gone, so no limit names what is left: the limited token is told 404, and an unlimited one removes it."""
    from tests.unit.api.routes.test_connection_limit_reads import _coverage_of

    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    real = store.Repo.meta

    def marker_goes(self):
        (self.dir / "repo.json").unlink(missing_ok=True)
        return real(self)

    monkeypatch.setattr(store.Repo, "meta", marker_goes)
    with patch("app.api.connection_limit.connection_coverage", _coverage_of):
        r = _limited(world).delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 404, r.text
    assert repo.leftover()


def test_a_limited_token_in_front_of_a_leftover_of_another_connector_gets_the_answers_of_a_missing_repository_and_touches_nothing(world, monkeypatch):
    from app.connectors.sources.local_repo import store as store_mod
    from tests.unit.api.routes.test_connection_limit_reads import _coverage_of

    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    repo.save_meta(connectorId="c2")
    world.registry.instances["c2"] = dict(world.registry.instances["c1"])
    _fail_removal(monkeypatch, repo)
    assert (repo.dir / ".removing").exists()

    def state():
        return sorted((str(p.relative_to(repo.dir)), p.lstat().st_mtime_ns) for p in [repo.dir, *repo.dir.rglob("*")])

    before, made = state(), len(world.created)
    url = f"/api/v1/local-repos/{KEY}"
    with patch("app.api.connection_limit.connection_coverage", _coverage_of):
        c = _limited(world)
        answers = {
            "get": c.get(url).status_code, "files": c.put(f"{url}/files", json={"files": [{"path": "n.py", "sha256": sha("n\n"), "content": "n\n"}]}).status_code,
            "manifest": c.post(f"{url}/manifest", json={"files": [], "complete": True}).status_code, "commit": c.post(f"{url}/commit").status_code,
            "delete": c.delete(url).status_code, "put": c.put(url, json={"name": "again"}).status_code,
        }
        listed = c.get("/api/v1/local-repos").json()["repos"]
    assert answers == {"get": 404, "files": 404, "manifest": 404, "commit": 404, "delete": 404, "put": 403}, answers
    assert listed == [] and state() == before and len(world.created) == made
    assert local_repos.delete_connector_instance.await_count == 0
    assert store_mod.Repo("org1", "u1", KEY).leftover()


def test_a_delete_whose_marker_goes_between_its_look_and_its_read_still_removes_the_folder(world, monkeypatch):
    """Two DELETEs of one key: the second looks, the first takes the marker, the second reads the metadata. It removes what is there (202)."""
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    real = store.Repo.meta

    def marker_goes(self):
        (self.dir / "repo.json").unlink(missing_ok=True)
        return real(self)

    monkeypatch.setattr(store.Repo, "meta", marker_goes)
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202, r.text
    assert not repo.dir.exists()


def _put_while_a_removal_is_mid_rmtree(world, monkeypatch, *, connector_exists):
    """``destroy`` holds the repository lock and is inside ``rmtree`` (marker taken, folder still there) when a PUT arrives; the PUT is released only
    after it has had every chance to act, and the removal then finishes. Returns the PUT's answer and the repository."""
    import threading

    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    repo = store_mod.Repo("org1", "u1", KEY)
    old_id = repo.meta()["connectorId"]
    if not connector_exists:
        world.registry.instances.pop(old_id)
    inside, release = threading.Event(), threading.Event()
    real = store_mod.shutil.rmtree

    def stalled(path, *a, **k):
        inside.set()
        assert release.wait(30)
        return real(path, *a, **k)

    monkeypatch.setattr(store_mod.shutil, "rmtree", stalled)
    removal = threading.Thread(target=repo.destroy)
    removal.start()
    assert inside.wait(30) and repo.dir.is_dir() and not (repo.dir / "repo.json").exists()  # mid-removal: lock held, marker gone, contents there
    answer: dict[str, object] = {}
    put = threading.Thread(target=lambda: answer.setdefault("r", world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "again"})))
    put.start()
    put.join(2)  # the PUT is either answered (409) or waiting for the lock: it has not registered over the half-removed folder
    assert not (repo.dir / "repo.json").exists() and len(world.created) == 1
    release.set()
    removal.join(30)
    put.join(30)
    assert not removal.is_alive() and not put.is_alive(), "deadlock"
    return answer["r"], repo, old_id


def test_a_put_that_arrives_mid_removal_while_the_connector_still_exists_is_a_409_and_makes_nothing(world, monkeypatch):
    r, repo, _ = _put_while_a_removal_is_mid_rmtree(world, monkeypatch, connector_exists=True)
    assert r.status_code == 409 and r.json()["detail"]["reasonCode"] == "repository_deleting", r.text
    assert len(world.created) == 1 and not (repo.dir / "repo.json").exists()


def test_a_put_that_arrives_mid_removal_after_the_connector_is_gone_registers_afresh_once_the_removal_has_finished(world, monkeypatch):
    r, repo, old_id = _put_while_a_removal_is_mid_rmtree(world, monkeypatch, connector_exists=False)
    assert r.status_code in (200, 201), r.text
    assert len(world.created) == 2 and repo.manifest() == {} and repo.meta()["connectorId"] != old_id  # one new connector, none of the old contents


@pytest.mark.parametrize("table", ["meta", "files"])
def test_a_damaged_repository_can_be_deleted(world, table):
    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    _damage(world, KEY, table)
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202, r.text
    assert not store_mod.Repo("org1", "u1", KEY).dir.exists()
    world.graph_module.delete_connector_instance.assert_awaited()  # its connector went with it (named by repo.json)


def test_the_status_of_a_repository_another_request_is_changing_is_a_503_the_client_retries(world, monkeypatch):
    _pushed(world, KEY)

    def busy(self):
        raise store.StoreError("repository_busy")

    monkeypatch.setattr(store.Repo, "file_count", busy)
    r = world.c.get(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 503 and r.headers["Retry-After"] == "5"
    assert r.json()["detail"]["reasonCode"] == "repository_busy"


def test_the_list_item_of_a_damaged_repository_is_a_local_repo_status_of_the_spec(world):
    import jsonschema

    spec = _load_spec()
    _pushed(world, KEY)
    _damage(world, KEY, "meta")
    item = world.c.get("/api/v1/local-repos").json()["repos"][0]

    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(spec["components"]["schemas"][node["$ref"].rsplit("/", 1)[1]])
            return {k: resolve(v) for k, v in node.items() if k != "nullable"}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    jsonschema.validate(item, resolve(spec["components"]["schemas"]["LocalRepoStatus"]))
    assert item["state"] == "unreadable" and isinstance(item["error"], str) and item["reasonCode"] == "state_unreadable"
    for path, op in (("/local-repos/{repoKey}", "get"), ("/local-repos/{repoKey}", "put"), ("/local-repos/{repoKey}/manifest", "post"),
                     ("/local-repos/{repoKey}/files", "put"), ("/local-repos/{repoKey}/commit", "post")):
        assert "409" in spec["paths"][path][op]["responses"], (path, op)


# ---- review cycle 12: the 409 bodies match the spec, a newer release is its own refusal, nothing is created before a refusal ---------------------
_SPEC_CACHE: dict = {}


def _load_spec() -> dict:
    """The OpenAPI file, parsed once per test run (it is about 100k lines): with the C loader where there is one, as the openapi-validator workflow does."""
    if not _SPEC_CACHE:
        from pathlib import Path

        import yaml

        spec_path = next(p for p in Path(__file__).resolve().parents if (p / "nodejs").is_dir()) / "nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml"
        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
        _SPEC_CACHE["spec"] = yaml.load(spec_path.read_text("utf-8"), Loader=loader)
    return _SPEC_CACHE["spec"]


def _spec_schema(name: str):
    spec = _load_spec()

    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(spec["components"]["schemas"][node["$ref"].rsplit("/", 1)[1]])
            return {k: resolve(v) for k, v in node.items() if k != "nullable"}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(spec["components"]["schemas"][name])


def test_the_register_409_for_a_repository_being_deleted_matches_the_spec(world):
    import jsonschema

    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    world.registry.instances["c1"]["status"] = "DELETING"
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert r.status_code == 409
    jsonschema.validate(r.json(), _spec_schema("LocalRepoRefusal"))
    assert r.json()["detail"]["reasonCode"] == "repository_deleting"


def test_the_register_409_for_the_repository_cap_matches_the_spec(world, monkeypatch):
    import jsonschema

    from app.connectors.sources.local_repo import store as store_mod

    monkeypatch.setitem(store_mod.DEFAULT_LIMITS, "maxReposPerUser", 1)
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "a"})
    r = world.c.put("/api/v1/local-repos/repo-key-0002", json={"name": "b"})
    assert r.status_code == 409
    jsonschema.validate(r.json(), _spec_schema("LocalRepoRefusal"))
    assert r.json()["detail"]["reasonCode"] == "repository_limit"


def test_the_register_409_for_a_damaged_repository_matches_the_spec(world):
    import jsonschema

    _pushed(world, KEY)
    _damage(world, KEY, "meta")
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert r.status_code == 409
    jsonschema.validate(r.json(), _spec_schema("LocalRepoRefusal"))


def _newer_release(world, key: str) -> None:
    from app.connectors.sources.local_repo import store as store_mod
    from app.connectors.sources.local_repo.manifest_db import ManifestDB

    with store_mod.Repo("org1", "u1", key)._db().tx() as conn:
        ManifestDB.set_meta(conn, "schema_version", 99)


def test_a_repository_of_a_newer_release_is_a_503_to_retry_not_a_409_to_delete(world):
    import jsonschema

    _pushed(world, KEY)
    _newer_release(world, KEY)
    r = world.c.get(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 503 and r.headers["Retry-After"] == "30"
    jsonschema.validate(r.json(), _spec_schema("LocalRepoRefusal"))
    assert r.json()["detail"]["reasonCode"] == "state_newer_release" and "delete" not in r.json()["detail"]["message"].lower()
    item = world.c.get("/api/v1/local-repos").json()["repos"][0]
    jsonschema.validate(item, _spec_schema("LocalRepoStatus"))
    assert item["reasonCode"] == "state_newer_release" and "delete" not in item["error"].lower()


def test_register_on_a_newer_release_repository_whose_connector_is_gone_changes_nothing(world):

    _pushed(world, KEY)
    _newer_release(world, KEY)
    world.registry.instances.clear()  # its connector no longer exists
    before = len(world.created)
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert r.status_code == 503
    assert len(world.created) == before and not world.registry.instances


@pytest.mark.parametrize("bad", ["{not json", '["not an object"]', ""])
def test_a_repository_with_an_unreadable_repo_json_can_be_deleted_and_does_not_break_the_list(world, bad):
    from app.connectors.sources.local_repo import store as store_mod

    other = "repo-key-0002"
    _pushed(world, KEY)
    _pushed(world, other)
    (store_mod.Repo("org1", "u1", KEY).dir / "repo.json").write_text(bad)
    assert world.c.get("/api/v1/local-repos").status_code == 200
    assert [x["repoKey"] for x in world.c.get("/api/v1/local-repos").json()["repos"]] == [other]
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202, r.text
    assert not store_mod.Repo("org1", "u1", KEY).dir.exists()


def test_the_list_marks_a_repository_whose_connector_could_not_be_read_with_the_code_of_the_single_read(world, monkeypatch):
    other = "repo-key-0002"
    _pushed(world, KEY)
    _pushed(world, other)
    real = local_repos._instance

    async def instance(request, connector_id):
        if connector_id == "c1":
            raise local_repos._graph_unavailable()
        return await real(request, connector_id)

    monkeypatch.setattr(local_repos, "_instance", instance)
    items = {x["repoKey"]: x for x in world.c.get("/api/v1/local-repos").json()["repos"]}
    assert items[KEY]["state"] == "unavailable" and items[KEY]["reasonCode"] == "graph_unavailable"  # not "busy": a retry of the same call is not what helps
    assert items[other]["name"] == "shop"
    import jsonschema

    jsonschema.validate(items[KEY], _spec_schema("LocalRepoStatus"))  # the code the list returns is one the spec allows


def test_the_list_marks_a_busy_repository_and_drops_a_vanished_one(world, monkeypatch):
    import jsonschema

    other = "repo-key-0002"
    _pushed(world, KEY)
    _pushed(world, other)
    real = store.Repo.file_count

    def sometimes(self):
        if self.key == KEY:
            raise store.StoreError("repository_busy")
        return real(self)

    monkeypatch.setattr(store.Repo, "file_count", sometimes)
    items = {x["repoKey"]: x for x in world.c.get("/api/v1/local-repos").json()["repos"]}
    assert items[KEY]["state"] == "unavailable" and items[KEY]["reasonCode"] == "repository_busy" and items[other]["name"] == "shop"
    jsonschema.validate(items[KEY], _spec_schema("LocalRepoStatus"))

    def gone(self):
        if self.key == KEY:
            raise FileNotFoundError("manifest.db")
        return real(self)

    monkeypatch.setattr(store.Repo, "file_count", gone)
    assert [x["repoKey"] for x in world.c.get("/api/v1/local-repos").json()["repos"]] == [other]


def test_delete_removes_a_leftover_folder_that_has_no_repo_json(world):
    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    repo = store_mod.Repo("org1", "u1", KEY)
    (repo.dir / "repo.json").unlink()
    assert world.c.get(f"/api/v1/local-repos/{KEY}").status_code == 404
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202, r.text
    assert not repo.dir.exists()
    assert world.c.delete(f"/api/v1/local-repos/{KEY}").status_code == 404  # nothing there now


def test_the_spec_declares_the_503_of_a_newer_release_on_register(world):
    spec = _spec_schema("LocalRepoRefusal")  # the schema the 503 refers to
    assert "state_newer_release" in spec["properties"]["detail"]["properties"]["reasonCode"]["enum"]
    put = _load_spec()["paths"]["/local-repos/{repoKey}"]["put"]["responses"]
    assert "503" in put and "Retry-After" in put["503"]["headers"]


def test_a_delete_that_lands_while_a_commit_waits_for_its_build_leaves_nothing_behind(world, monkeypatch):
    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    repo = store_mod.Repo("org1", "u1", KEY)
    real = store_mod.Repo.wait_commit

    def delete_meanwhile(self, epoch, timeout=None, incarnation=None):
        result = real(self, epoch, timeout, incarnation)
        store_mod.Repo("org1", "u1", KEY).destroy()  # the DELETE lands here
        return result

    monkeypatch.setattr(store_mod.Repo, "wait_commit", delete_meanwhile)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={"excluded": {"x": 3}})
    assert r.status_code == 404, r.text
    assert not repo.dir.exists(), sorted(p.name for p in repo.dir.rglob("*"))


def _replace(key: str, epochs: int) -> store.Repo:
    """The DELETE of ``key`` and a register of the same key, whose own pushes publish ``epochs`` epochs."""
    store.Repo("org1", "u1", key).destroy()
    replacement = store.Repo("org1", "u1", key)
    replacement.save_meta(name="shop", connectorId="c2", clientExcluded={"theirs": 1})
    for n in range(epochs):
        replacement.store([{"path": f"r{n}.py", "sha256": sha(f"r = {n}\n"), "content": f"r = {n}\n"}])
        replacement.commit()
    return replacement


def test_a_commit_whose_repository_is_replaced_while_it_waits_writes_nothing_on_the_replacement(world, monkeypatch):
    _pushed(world, KEY)
    world.c.put(f"/api/v1/local-repos/{KEY}/files", json={"files": [{"path": "b.py", "sha256": sha("b = 1\n"), "content": "b = 1\n"}]})
    real = store.Repo.wait_commit
    replaced = []

    def replaced_meanwhile(self, epoch, timeout=None, incarnation=None):
        real(self, epoch, timeout, incarnation)
        if not replaced:  # this call's wait only: the replacement's own commits wait as usual
            replaced.append(True)
            _replace(KEY, epoch + 1)  # the replacement's epochs pass this call's own
        return real(self, epoch, timeout, incarnation)

    monkeypatch.setattr(store.Repo, "wait_commit", replaced_meanwhile)
    before = len(world.submitted)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={"excluded": {"mine": 3}})
    assert r.status_code == 404, r.text
    assert store.Repo("org1", "u1", KEY).meta()["clientExcluded"] == {"theirs": 1}
    assert all(spec.connector_id != "c2" for spec in world.submitted[before:])  # its publication is not this push's


def test_a_commit_whose_repository_is_replaced_while_its_status_is_read_answers_404(world, monkeypatch):
    _pushed(world, KEY)
    real = local_repos._status

    async def replaced_meanwhile(request, repo, **kw):
        out = await real(request, repo, **kw)
        _replace(KEY, 0)
        return out

    monkeypatch.setattr(local_repos, "_status", replaced_meanwhile)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={})
    assert r.status_code == 404, r.text


def test_the_wait_for_a_commit_ends_with_its_repository_not_with_the_one_registered_in_its_place(world):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    repo.store([{"path": "b.py", "sha256": sha("b = 1\n"), "content": "b = 1\n"}])
    status = repo.request_commit()
    assert status["incarnation"]
    repo.wait_commit(status["requestedEpoch"], 30, status["incarnation"])
    _replace(KEY, status["requestedEpoch"] + 1)
    with pytest.raises(FileNotFoundError):
        repo.wait_commit(status["requestedEpoch"], 5, status["incarnation"])
    with pytest.raises(FileNotFoundError):
        repo.commit_status_of(status["incarnation"])
    assert not repo.update_meta(incarnation=status["incarnation"], clientExcluded={"mine": 3})
    assert repo.meta()["clientExcluded"] == {"theirs": 1}
    assert repo.update_meta(clientExcluded={"any": 1})  # without one, whichever repository stands under the key


def test_a_published_kick_after_the_repository_was_replaced_kicks_and_stamps_nothing_of_the_replacement(world):
    import asyncio

    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    incarnation = repo.current_incarnation()
    replacement = _replace(KEY, 0)
    loop = asyncio.new_event_loop()
    try:
        before = len(world.submitted)
        # What the build's thread runs once the original repository has published, after the replacement registered.
        local_repos._kick_when_published("org1", world.graph, repo, loop, local_repos._Kick(), incarnation)()
        assert all(spec.connector_id != "c2" for spec in world.submitted[before:])
        assert "kickedAt" not in replacement.meta()
        loop.run_until_complete(local_repos._kick_org("org1", world.graph, repo, "c1", incarnation))
        assert "kickedAt" not in replacement.meta()
    finally:
        loop.close()


def test_the_first_commit_of_a_registered_repository_is_bound_to_it_and_a_removed_one_is_not_made_again(world):
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    repo = store.Repo("org1", "u1", KEY)
    first = repo.ensure_incarnation()
    assert first and repo.ensure_incarnation() == first == repo.request_commit(incarnation=first)["incarnation"]
    repo.destroy()
    with pytest.raises(FileNotFoundError):
        repo.ensure_incarnation()
    assert not repo.dir.exists()


def test_a_commit_is_queued_only_on_the_repository_the_call_named(world):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    incarnation = repo.current_incarnation()
    replacement = _replace(KEY, 0)
    before = replacement.commit_status()
    with pytest.raises(FileNotFoundError):
        repo.request_commit(incarnation=incarnation)
    assert replacement.commit_status()["epoch"] == before["epoch"]


def test_a_commit_whose_repository_is_replaced_before_it_is_queued_answers_404(world, monkeypatch):
    _pushed(world, KEY)
    real = store.Repo.request_commit

    def replaced_first(self, on_published=None, *, incarnation=None):
        _replace(KEY, 0)
        return real(self, on_published, incarnation=incarnation)

    monkeypatch.setattr(store.Repo, "request_commit", replaced_first)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={"excluded": {"mine": 3}})
    assert r.status_code == 404, r.text
    assert store.Repo("org1", "u1", KEY).meta()["clientExcluded"] == {"theirs": 1}


def test_a_wait_bound_to_a_removed_repository_ends_at_once_while_the_replacement_builds(world):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    status = repo.request_commit()
    repo.wait_commit(status["requestedEpoch"], 30, status["incarnation"])
    replacement = _replace(KEY, 0)
    release, let_go = threading.Event(), threading.Event()
    real = store.Repo._run_builds

    def held(self, run):
        release.wait(30)
        let_go.set()
        return real(self, run)

    try:
        with patch.object(store.Repo, "_run_builds", held):
            replacement.store([{"path": "z.py", "sha256": sha("z = 1\n"), "content": "z = 1\n"}])
            replacement.request_commit()  # its build is held running
            cond = store._builds[str(repo.dir)].cond
            with patch.object(cond, "wait", wraps=cond.wait) as waited, pytest.raises(FileNotFoundError):
                repo.wait_commit(status["requestedEpoch"] + 5, None, status["incarnation"])
            waited.assert_not_called()  # at once: it never blocked on the replacement's build
            assert not let_go.is_set()  # and that build was still held when it ended
    finally:
        release.set()


def test_an_identity_check_that_cannot_read_the_database_raises(world, monkeypatch):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    incarnation = repo.current_incarnation()

    def unreadable(self):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store.ManifestDB, "read", unreadable)
    with pytest.raises(sqlite3.OperationalError):
        repo.is_incarnation(incarnation)


def test_the_status_a_commit_answers_with_never_kicks_or_stamps_a_replacement(world, monkeypatch):
    _pushed(world, KEY)
    world.registry.instances["c2"] = {"createdBy": "u1", "name": "shop", "status": None, "isActive": True}
    real = local_repos._status
    replacements = []

    async def replaced_first(request, repo, **kw):
        # Replaced after the commit's own checks, before its reply's status is read: published, with a sync to start.
        replacements.append(_replace(KEY, 1))
        return await real(request, repo, **kw)

    monkeypatch.setattr(local_repos, "_status", replaced_first)
    before = len(world.submitted)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={})
    assert r.status_code == 404, r.text
    assert all(spec.connector_id != "c2" for spec in world.submitted[before:])
    assert "kickedAt" not in replacements[0].meta()


def test_a_commit_whose_repository_goes_while_its_metadata_is_read_answers_404(world, monkeypatch):
    _pushed(world, KEY)

    def removed(self, incarnation):
        raise FileNotFoundError(str(self.dir))

    monkeypatch.setattr(store.Repo, "meta_of", removed)
    assert world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={}).status_code == 404


@pytest.mark.parametrize("call", ["update_meta", "commit_status_of", "is_incarnation"])
def test_every_store_call_of_a_commit_answers_a_busy_repository_with_a_retryable_503(world, monkeypatch, call):
    """Each store call the commit route makes after queueing its build: lock contention there is the 503 the client retries, never a 500."""
    _pushed(world, KEY)
    armed = {"on": False}
    # Armed just before the route's own call, so the commit's earlier steps (and the store's internal uses) run as usual.
    arm_after = {"update_meta": "wait_commit", "commit_status_of": "meta_of", "is_incarnation": "_status"}[call]
    if arm_after == "_status":
        real_status = local_repos._status

        async def status_then_arm(request, repo, **kw):
            reply = await real_status(request, repo, **kw)
            armed["on"] = True
            return reply

        monkeypatch.setattr(local_repos, "_status", status_then_arm)
    else:
        real_step = getattr(store.Repo, arm_after)

        def step_then_arm(self, *a, **kw):
            result = real_step(self, *a, **kw)
            armed["on"] = True
            return result

        monkeypatch.setattr(store.Repo, arm_after, step_then_arm)
    real_call = getattr(store.Repo, call)

    def busy(self, *a, **kw):
        if armed["on"] and (call != "update_meta" or "clientExcluded" in kw):  # not the build thread's own kick stamp
            armed["on"] = False
            raise store.StoreError("repository_busy")
        return real_call(self, *a, **kw)

    monkeypatch.setattr(store.Repo, call, busy)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["reasonCode"] == "repository_busy"


@pytest.mark.parametrize("failure", [OSError(5, "I/O error"), store.StoreError("repository_busy"), sqlite3.OperationalError("disk I/O error")])
def test_a_sync_that_was_started_is_reported_accepted_when_its_kick_cannot_be_stamped(world, monkeypatch, failure):
    """The stamp only spaces out the status poll's restarts: once the dispatcher took the sync, a failed stamp does not turn the commit into an error."""
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    put_files(world, **{"a.py": "a = 1\n"})
    real = store.Repo.update_meta

    def unstampable(self, **updates):
        if "kickedAt" in updates:
            raise failure
        return real(self, **updates)

    monkeypatch.setattr(store.Repo, "update_meta", unstampable)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={})
    assert r.status_code == 202, r.text
    # Unstamped, the reply's status may start it once more: the early restart the stamp would have spaced out.
    assert world.submitted and {s.connector_id for s in world.submitted} == {"c1"}


def test_a_kick_whose_stamp_fails_logs_it_once_without_raising(world, monkeypatch, caplog):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    before = len(world.submitted)

    def unstampable(self, **updates):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(store.Repo, "update_meta", unstampable)
    with caplog.at_level("WARNING", logger=local_repos.logger.name):
        asyncio.run(local_repos._kick_org("org1", world.graph, repo, "c1"))
    assert [s.connector_id for s in world.submitted[before:]] == ["c1"]
    lines = [r for r in caplog.records if r.getMessage() == "local_repo.kick_stamp_failed"]
    assert len(lines) == 1 and lines[0].connector_id == "c1"


def test_a_push_during_a_sync_is_accepted_when_the_follow_up_cannot_be_noted(world, monkeypatch, caplog):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    repo.update_meta(kickedAt=0)

    async def no_graph(*_a: object) -> None:
        raise ConnectionRefusedError("the store is down")

    monkeypatch.setattr(local_repos, "submit_or_owe", no_graph)
    r = world.c.post(f"/api/v1/local-repos/{KEY}/commit", json={})
    assert r.status_code == 202, r.text
    assert not repo.meta()["kickedAt"]  # so the next status poll starts it
    caplog.clear()
    with caplog.at_level("WARNING", logger=local_repos.logger.name):
        asyncio.run(local_repos._kick_org("org1", world.graph, repo, "c1"))
    failure_line(caplog.records, "local_repo.kick_failed", "unavailable", logging.WARNING, "the store is down")


def test_a_kick_that_was_not_queued_is_not_stamped(world, monkeypatch):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    repo.update_meta(kickedAt=0)
    monkeypatch.setattr(local_repos, "submit_or_owe", AsyncMock(return_value=SubmitResult.FAILED))
    asyncio.run(local_repos._kick_org("org1", world.graph, repo, "c1"))
    assert not repo.meta()["kickedAt"]


def test_a_repository_whose_registration_is_gone_is_not_the_one_its_database_names(world):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    incarnation = repo.current_incarnation()
    (repo.dir / "repo.json").unlink()  # a removal half made: the database is still there to read
    with pytest.raises(FileNotFoundError):
        repo.current_incarnation()
    assert not repo.is_incarnation(incarnation)


def test_a_publication_call_bound_to_a_removed_repository_is_not_told_of_the_replacement(world):
    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    incarnation = repo.current_incarnation()
    replacement = _replace(KEY, 0)
    told = []
    # What request_commit hands over once its transaction is done, here after the key was registered again.
    repo._attach(1, lambda: told.append(True), incarnation)
    for n in range(2):
        replacement.store([{"path": f"z{n}.py", "sha256": sha(f"z = {n}\n"), "content": f"z = {n}\n"}])
        replacement.commit()
    assert told == []


def test_a_kick_after_the_repository_was_deleted_does_not_make_it_again(world):
    import asyncio

    from app.connectors.sources.local_repo import store as store_mod

    _pushed(world, KEY)
    repo = store_mod.Repo("org1", "u1", KEY)
    repo.destroy()
    asyncio.run(world.graph_module._kick_org("org1", world.graph, repo, "c1"))
    assert not repo.dir.exists()


def test_register_deleted_between_its_connector_and_its_id_removes_the_connector_it_made(world, monkeypatch):
    from app.connectors.sources.local_repo import store as store_mod

    real = store_mod.Repo.update_meta

    def deleted_meanwhile(self, **updates):
        if "connectorId" in updates:
            self.destroy()  # the DELETE lands here
        return real(self, **updates)

    monkeypatch.setattr(store_mod.Repo, "update_meta", deleted_meanwhile)
    r = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert r.status_code == 404, r.text
    world.graph_module.delete_connector_instance.assert_awaited_once()
    assert world.graph_module.delete_connector_instance.await_args.args[0] == "c1"  # the one the register made
    assert not store_mod.Repo("org1", "u1", KEY).dir.exists()


def test_a_build_that_publishes_while_the_sync_state_is_computed_is_not_reported_ready(world, monkeypatch):
    """The commit's progress is read before the sync's state: a build that finishes in between leaves the answer ``syncing``, never the previous
    generation's ``ready``."""
    world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    repo = store.Repo("org1", "u1", KEY)
    published = {"yes": False}

    async def sync_state(request, repo, **kw):
        published["yes"] = True  # the build finishes while this is computed
        return {"state": "ready"}

    def commit_status():
        return {"epoch": 2, "committedEpoch": 2, "state": "idle", "reason": ""} if published["yes"] else {"epoch": 2, "committedEpoch": 1, "state": "building", "reason": ""}

    monkeypatch.setattr(local_repos, "_status_of_sync", sync_state)
    monkeypatch.setattr(repo, "commit_status", commit_status)
    out = asyncio.run(local_repos._status(SimpleNamespace(state=SimpleNamespace(user={})), repo))
    assert out["state"] == "syncing"


PENDING = {"QUEUED", "IN_PROGRESS", "NOT_STARTED"}
OPENAPI = Path(__file__).resolve().parents[5] / "nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml"


def _get(world):
    return world.c.get(f"/api/v1/local-repos/{KEY}").json()


def _listed(world):
    return world.c.get("/api/v1/local-repos").json()["repos"]


def _set(world, by: dict[str, int]):
    world.stats["data"]["stats"] = {"total": sum(by.values()), "indexingStatus": by}


def _expected(by: dict[str, int]) -> str:
    if any(by.get(k) for k in PENDING):
        return "indexing"
    if by.get("FAILED") and not by.get("COMPLETED"):
        return "failed"
    return "ready"


COMBOS = [
    {"COMPLETED": 3, "FAILED": 1},
    {"COMPLETED": 1, "FAILED": 9},
    {"COMPLETED": 2, "FAILED": 1, "FILE_TYPE_NOT_SUPPORTED": 2},
    {"COMPLETED": 2, "FAILED": 1, "AUTO_INDEX_OFF": 1, "EMPTY": 1},
    {"COMPLETED": 2, "FAILED": 1, "QUEUED": 1},
    {"COMPLETED": 2, "FAILED": 1, "IN_PROGRESS": 1},
    {"COMPLETED": 2, "FAILED": 1, "NOT_STARTED": 1},
    {"FAILED": 3},
    {"FAILED": 1, "FILE_TYPE_NOT_SUPPORTED": 2},
    {"FAILED": 1, "QUEUED": 1},
    {"COMPLETED": 4},
    {"FILE_TYPE_NOT_SUPPORTED": 2, "EMPTY": 1},
]


class TestReadyWithFailedFiles:
    """A repo whose records are all finished, some FAILED, is "ready" with a note (never "partial")."""

    @pytest.mark.parametrize("by", COMBOS, ids=lambda b: "+".join(f"{k}{v}" for k, v in b.items()))
    def test_every_mix_of_record_states_is_never_partial_with_a_note_only_when_ready_with_failures(self, world, by):
        """Every mix of record states maps to indexing/failed/ready, never partial; the note shows only on ready with FAILED."""
        _synced(world)
        _set(world, by)
        st = _get(world)
        assert st["state"] == _expected(by) and st["state"] != "partial"
        assert ("note" in st) == (st["state"] == "ready" and bool(by.get("FAILED")))
        assert st["indexing"]["failed"] == by.get("FAILED", 0)
        assert st["indexing"]["skipped"] == sum(by.get(k, 0) for k in ("FILE_TYPE_NOT_SUPPORTED", "AUTO_INDEX_OFF", "EMPTY"))

    def test_no_records_yet_with_files_pushed_is_indexing_not_ready(self, world):
        """No records yet (but files pushed) stays indexing, with no note."""
        _synced(world)
        _set(world, {})
        st = _get(world)
        assert st["state"] == "indexing" and "note" not in st

    @pytest.mark.parametrize("n", [1, 2, 50, 51, 1234])
    def test_the_note_counts_every_failed_file_not_the_capped_list(self, world, n):
        """The note's count is indexing.failed, even past the 50-row failedFiles cap."""
        _synced(world)
        _set(world, {"COMPLETED": 1, "FAILED": n})
        st = _get(world)
        assert st["state"] == "ready" and st["note"].startswith(f"{n} file(s) could not be indexed")
        assert "GET" in st["note"] and "earlier copy" in st["note"] and "partial" not in st["note"]

    @pytest.mark.parametrize("graph_state", ["never_built", "building", "waiting_on_indexing", "retrying", "stale", "unknown"])
    def test_never_ready_while_the_code_graph_is_not_built_even_with_failures(self, world, monkeypatch, graph_state):
        """A FAILED file does not let ready (or its note) through while the code graph is still pending."""
        _synced(world)
        _set(world, {"COMPLETED": 3, "FAILED": 1})
        monkeypatch.setattr(local_repos, "_graph_status", AsyncMock(return_value=(graph_state, None)))
        st = _get(world)
        assert st["state"] == "indexing" and "note" not in st and st["codeGraph"] == graph_state
        assert [r["state"] for r in _listed(world)] == ["indexing"]

    def test_a_graph_stale_against_the_last_push_holds_back_ready_with_failures(self, world):
        """A build older than the last upload makes it indexing/stale, not ready, even with FAILED files."""
        _synced(world)
        _set(world, {"COMPLETED": 3, "FAILED": 1})
        world.built.at = 1
        st = _get(world)
        assert (st["state"], st["codeGraph"]) == ("indexing", "stale") and "note" not in st

    @pytest.mark.parametrize("graph_state", ["failed", "too_large"])
    def test_a_failed_graph_still_fails_the_repository(self, world, monkeypatch, graph_state):
        """A failed code graph is "failed" whatever the FAILED record count; no ready note."""
        _synced(world)
        _set(world, {"COMPLETED": 3, "FAILED": 1})
        monkeypatch.setattr(local_repos, "_graph_status", AsyncMock(return_value=(graph_state, None)))
        st = _get(world)
        assert st["state"] == "failed" and "note" not in st

    def test_no_code_graph_and_kill_switch_off_are_ready_with_the_note(self, world, monkeypatch):
        """With no code (no_code) or the graph switched off, a repo with a FAILED file is ready with the note."""
        _synced(world)
        _set(world, {"COMPLETED": 3, "FAILED": 2})
        monkeypatch.setattr(local_repos, "_graph_status", AsyncMock(return_value=("no_code", None)))
        assert (_get(world)["state"], "2 file" in _get(world)["note"]) == ("ready", True)
        monkeypatch.setattr(local_repos, "_graph_status", AsyncMock(return_value=("building", None)))
        monkeypatch.setattr(local_repos, "CODE_GRAPH_ENABLED", False)
        st = _get(world)
        assert st["state"] == "ready" and "codeGraph" not in st and st["note"].startswith("2 file(s)")

    @pytest.mark.parametrize("by", COMBOS, ids=lambda b: "+".join(f"{k}{v}" for k, v in b.items()))
    def test_list_and_single_get_agree_on_state_note_and_counts(self, world, by):
        """The list (which clients poll) gives the same state, note and counts as the repo's GET; only GET has failedFiles."""
        _synced(world)
        _set(world, by)
        world.graph.get_documents_paginated.return_value = [{"externalRecordId": "x.py", "reason": "boom"}] if by.get("FAILED") else []
        one, (listed,) = _get(world), _listed(world)
        for k in ("state", "note", "indexing", "codeGraph"):
            assert one.get(k) == listed.get(k), k
        assert "failedFiles" not in listed
        assert ("failedFiles" in one) == bool(by.get("FAILED"))

    def test_the_register_answer_also_says_ready_with_the_note(self, world):
        """The re-register (PUT) answer uses the same status: ready + note, never partial, no failedFiles."""
        _synced(world)
        _set(world, {"COMPLETED": 3, "FAILED": 1})
        reg = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}).json()
        assert reg["state"] == "ready" and reg["note"].startswith("1 file(s)") and "failedFiles" not in reg

    def test_a_failed_file_fixed_by_a_reindex_drops_the_note(self, world):
        """Once the FAILED record is re-queued and completes, ready has no note and no failedFiles."""
        _synced(world)
        _set(world, {"COMPLETED": 3, "FAILED": 1})
        assert "note" in _get(world)
        _set(world, {"COMPLETED": 3, "QUEUED": 1})
        assert (_get(world)["state"], "note" in _get(world)) == ("indexing", False)
        _set(world, {"COMPLETED": 4})
        st = _get(world)
        assert st["state"] == "ready" and "note" not in st and "failedFiles" not in st

    def test_unknown_status_values_count_as_skipped_and_do_not_block_ready(self, world):
        """A record status the route does not name (e.g. PAUSED) is counted as skipped; ready+note still holds."""
        _synced(world)
        _set(world, {"COMPLETED": 2, "FAILED": 1, "PAUSED": 1})
        st = _get(world)
        assert st["state"] == "ready" and st["indexing"]["skipped"] == 1 and st["note"].startswith("1 file(s)")

    def test_the_openapi_spec_documents_no_partial_state(self):
        """The OpenAPI LocalRepoStatus must match the route: no `partial` state, and `note` is described for `ready`."""
        spec = yaml.safe_load(OPENAPI.read_text())
        schema = spec["components"]["schemas"]["LocalRepoStatus"]["properties"]
        assert "partial" not in schema["state"]["enum"]
        assert "partial" not in schema["note"]["description"]
        assert "`partial`" not in spec["paths"]["/local-repos/{repoKey}"]["get"]["description"]


@contextlib.contextmanager
def _flock_held(path: Path):
    """``path`` locked as another server process would hold it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _busy_lock(monkeypatch, which: str):
    """The user's registration lock, or ``KEY``'s own repository lock, held elsewhere, with a wait short enough to run out."""
    repo = store.Repo("org1", "u1", KEY)
    if which == "registration":
        monkeypatch.setattr(store, "REGISTRATION_LOCK_WAIT_SECONDS", 0.2)
        return _flock_held(repo.dir.parent.parent / ".u1.register.lock")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.2)
    return _flock_held(repo.dir / ".repo.lock")


def _assert_busy(r) -> None:
    assert r.status_code == 503 and r.headers["retry-after"] == "5", (r.status_code, r.text)
    assert r.json() == {"detail": local_repos.BUSY} and local_repos.BUSY["reasonCode"] == "repository_busy", r.text


def test_a_put_that_cannot_take_the_registration_lock_in_time_is_a_503_that_makes_nothing(world, monkeypatch):
    with _busy_lock(monkeypatch, "registration"):
        _assert_busy(world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}))
    assert world.created == [] and not store.Repo("org1", "u1", KEY).dir.exists()
    assert world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}).status_code == 201


@pytest.mark.parametrize("busy", ["registration", "repository"])
def test_a_delete_that_can_name_no_connector_and_finds_a_lock_held_is_a_503_that_changes_nothing(world, monkeypatch, busy):
    store.Repo("org1", "u1", KEY).save_meta(name="shop", connectorId=None)
    with _busy_lock(monkeypatch, busy):
        _assert_busy(world.c.delete(f"/api/v1/local-repos/{KEY}"))
    assert store.Repo("org1", "u1", KEY).exists()


@pytest.mark.parametrize("busy", ["registration", "repository"])
def test_a_delete_whose_connector_is_already_being_deleted_answers_202_when_a_lock_is_held(world, monkeypatch, busy):
    """A retry would be refused as already deleting, and the connector's deletion event removes the files: the DELETE is accepted, not to be retried."""
    _pushed(world, KEY)
    with _busy_lock(monkeypatch, busy):
        r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202 and r.json() == {"repoKey": KEY, "state": "deleting"}, r.text
    local_repos.delete_connector_instance.assert_awaited_once()
    assert store.Repo("org1", "u1", KEY).exists()  # left for the event


@pytest.mark.parametrize("busy", ["registration", "repository"])
def test_a_delete_whose_connector_is_gone_and_finds_a_lock_held_is_a_503_to_retry(world, monkeypatch, busy):
    _pushed(world, KEY)
    world.registry.instances.clear()  # no deletion event will come for it
    with _busy_lock(monkeypatch, busy):
        _assert_busy(world.c.delete(f"/api/v1/local-repos/{KEY}"))
    assert store.Repo("org1", "u1", KEY).exists()
    local_repos.delete_connector_instance.assert_not_awaited()
    assert world.c.delete(f"/api/v1/local-repos/{KEY}").status_code == 202
    assert not store.Repo("org1", "u1", KEY).dir.exists()


def test_a_limited_token_is_answered_without_waiting_for_the_registration_lock(world, monkeypatch):
    from tests.unit.api.routes.test_connection_limit_reads import _coverage_of

    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    repo.save_meta(connectorId=None)  # a registration under way, which no limit names
    with patch("app.api.connection_limit.connection_coverage", _coverage_of), _busy_lock(monkeypatch, "registration"):
        c = _limited(world)
        url = f"/api/v1/local-repos/{KEY}"
        assert (c.delete(url).status_code, c.put(url, json={"name": "x"}).status_code) == (404, 403)


async def _queued_puts(world, keys):
    import httpx

    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://t")
    return client, [asyncio.create_task(client.put(f"/api/v1/local-repos/{k}", json={"name": "n"})) for k in keys]


async def test_a_put_queued_behind_another_in_this_process_gives_up_after_one_wait(world, monkeypatch):
    monkeypatch.setattr(store, "REGISTRATION_LOCK_WAIT_SECONDS", 0.2)
    queue = local_repos._user_register_locks[("org1", "u1")] = asyncio.Lock()
    async with queue:  # a registration ahead of it that does not finish
        client, (put,) = await _queued_puts(world, [KEY])
        async with client:
            _assert_busy(await asyncio.wait_for(put, 20))
    assert world.created == [] and not queue.locked()


async def test_the_wait_behind_another_registration_counts_towards_the_wait_for_the_lock(world, monkeypatch):
    """One wait covers the turn in this process and the lock across processes; two full waits would outlast the gateway."""
    monkeypatch.setattr(store, "REGISTRATION_LOCK_WAIT_SECONDS", 30)
    real, waits, arrived = store.registration_lock, [], asyncio.Event()
    real_repo = local_repos._repo

    def lock(user_dir, wait):
        waits.append(wait)
        return real(user_dir, wait)

    def repo(request, key):
        arrived.set()
        return real_repo(request, key)

    monkeypatch.setattr(store, "registration_lock", lock)
    monkeypatch.setattr(local_repos, "_repo", repo)
    queue = local_repos._user_register_locks[("org1", "u1")] = asyncio.Lock()
    await queue.acquire()
    client, (put,) = await _queued_puts(world, [KEY])
    async with client:
        assert await until(arrived.is_set)
        assert await until(lambda: bool(queue._waiters))
        queue.release()
        assert (await put).status_code == 201
    assert len(waits) == 1 and 0 < waits[0] < 30


async def test_one_processs_registrations_take_turns_before_they_reach_the_file_lock(world, monkeypatch):
    """In order, and one poller: the others wait on this process's queue, not on the file."""
    real, entered = store.registration_lock, []
    creating, finish = asyncio.Event(), asyncio.Event()
    real_create = local_repos.create_connector_instance

    def lock(user_dir, wait):
        entered.append(user_dir)
        return real(user_dir, wait)

    async def slow_create(request, graph):
        creating.set()
        await finish.wait()
        return await real_create(request, graph)

    monkeypatch.setattr(store, "registration_lock", lock)
    monkeypatch.setattr(local_repos, "create_connector_instance", slow_create)
    local_repos._user_register_locks.clear()
    client, tasks = await _queued_puts(world, ["repo-key-aaaa", "repo-key-bbbb", "repo-key-cccc"])
    async with client:
        assert await until(creating.is_set)
        queue = local_repos._user_register_locks[("org1", "u1")]
        assert await until(lambda: len(entered) > 1 or len(queue._waiters or ()) == 2)
        assert len(entered) == 1
        finish.set()
        assert [r.status_code for r in await asyncio.gather(*tasks)] == [201, 201, 201]


@pytest.mark.parametrize("write", ["save_meta", "update_meta", "clear_leftover", "rename"])
async def test_a_cancelled_put_keeps_the_registration_lock_until_its_write_has_finished(world, monkeypatch, write):
    repo = store.Repo("org1", "u1", KEY)
    if write == "clear_leftover":
        repo.dir.mkdir(parents=True)
        (repo.dir / "left").write_text("x")
    if write == "rename":
        assert world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "old"}).status_code == 201
    method = "update_meta" if write == "rename" else write
    writing, finish, written = threading.Event(), threading.Event(), []
    real = getattr(store.Repo, method)

    def slow(self, *args, **kwargs):
        writing.set()
        assert finish.wait(20)
        out = real(self, *args, **kwargs)
        written.append(True)
        return out

    monkeypatch.setattr(store.Repo, method, slow)
    client, (put,) = await _queued_puts(world, [KEY])
    async with client:
        assert await until(writing.is_set)
        put.cancel()
        with pytest.raises(store.StoreError):
            async with store.registration_lock(repo.dir.parent, 0.1):
                pass
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await put
        async with store.registration_lock(repo.dir.parent, 10):
            assert written == [True]


def _deleting_removes_the_connector(world) -> None:
    async def delete(connector_id, request, graph):
        del world.registry.instances[connector_id]

    local_repos.delete_connector_instance.side_effect = delete


def test_a_put_that_cannot_record_the_connector_it_made_deletes_it_and_can_be_retried(world, monkeypatch):
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.2)
    _deleting_removes_the_connector(world)
    repo = store.Repo("org1", "u1", KEY)
    real_create, held = local_repos.create_connector_instance, []

    async def create_then_the_repository_is_held(request, graph):
        out = await real_create(request, graph)
        held.append(_flock_held(repo.dir / ".repo.lock"))
        held[-1].__enter__()
        return out

    monkeypatch.setattr(local_repos, "create_connector_instance", create_then_the_repository_is_held)
    try:
        _assert_busy(world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}))
    finally:
        held.pop().__exit__(None, None, None)
    assert world.registry.instances == {}
    monkeypatch.setattr(local_repos, "create_connector_instance", real_create)
    retried = world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert retried.status_code == 201 and list(world.registry.instances) == [retried.json()["connectorId"]]


@pytest.mark.parametrize("delete_fails", [False, True])
def test_a_put_whose_write_of_the_connector_fails_answers_that_failure_and_leaves_no_connector(world, monkeypatch, delete_fails):
    _deleting_removes_the_connector(world)
    if delete_fails:
        local_repos.delete_connector_instance.side_effect = RuntimeError("graph down")

    def full(self, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store.Repo, "update_meta", full)
    with pytest.raises(OSError, match="No space left"):
        world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    local_repos.delete_connector_instance.assert_awaited_once()
    assert list(world.registry.instances) == (["c1"] if delete_fails else [])


def _local_client(world):
    import httpx

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=world.c.app), base_url="http://t")


@contextlib.contextmanager
def _repo_lock_held(repo: store.Repo, kind: str, seconds: float):
    """``repo``'s lock held by another server process (``file``) or another thread of this one (``thread``), for at most ``seconds``."""
    taken, release = threading.Event(), threading.Event()

    def hold() -> None:
        with contextlib.ExitStack() as held:
            if kind == "file":
                held.enter_context(_flock_held(repo.dir / ".repo.lock"))
            else:
                held.enter_context(store._lock_for(str(repo.dir)))
            taken.set()
            release.wait(seconds)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert taken.wait(20)
        yield holder
    finally:
        release.set()
        holder.join(20)


@pytest.mark.parametrize("kind", ["file", "thread"])
@pytest.mark.parametrize(("method", "state"), [("file_count", "registered"), ("save_meta", "new"), ("update_meta", "renamed")])
def test_a_registrations_store_call_waits_for_a_busy_repository_only_as_long_as_the_turn(world, monkeypatch, method, state, kind):
    """The repository becomes busy just as the call starts. The user's other registrations wait behind this one, so it stops with the turn."""
    if state != "new":
        _pushed(world, KEY)
    made = len(world.created)
    monkeypatch.setattr(store, "REGISTRATION_LOCK_WAIT_SECONDS", 1)
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 30)
    if method == "file_count":
        monkeypatch.setattr(store.Repo, "_versioned_work", lambda self, db: {"other"})  # an open that has work to do, which is done under the lock
    real = getattr(store.Repo, method)

    still_held: list[bool] = []

    def busy(self, *args, **kwargs):
        # The holder keeps the repository for longer than the turn but well within the repository's own wait, so a
        # call that waits as long as the repository allows gets it once the holder lets go, and is not refused.
        with _repo_lock_held(self, kind, 8) as holder:
            try:
                return real(self, *args, **kwargs)
            finally:
                still_held.append(holder.is_alive())

    monkeypatch.setattr(store.Repo, method, busy)
    _assert_busy(world.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop2" if state == "renamed" else "shop"}))
    assert still_held == [True] and len(world.created) == made


def test_a_queue_left_by_a_closed_event_loop_does_not_fail_the_next_registration(world, monkeypatch):
    """The user's queue is bound to the loop it was first waited on, so it must not outlive its waiters."""
    monkeypatch.setattr(store, "REGISTRATION_LOCK_WAIT_SECONDS", 5)

    async def two_at_once(first: str, second: str) -> list[int]:
        async with _local_client(world) as client:
            done = await asyncio.gather(*(client.put(f"/api/v1/local-repos/{key}", json={"name": key}) for key in (first, second)))
        return [r.status_code for r in done]

    assert asyncio.run(two_at_once(KEY, "feedfacecafebeef")) == [201, 201]
    assert asyncio.run(two_at_once("0123456789abcdef", "fedcba9876543210")) == [201, 201]


async def test_a_registration_cancelled_while_it_removes_old_files_still_accounts_their_bytes(world, monkeypatch):
    """The store's lock is busy while the files go, so the count is corrected after the turn, which the cancelled registration must still do."""
    repo = store.Repo("org1", "u1", KEY)
    await asyncio.to_thread(_pushed, world, KEY)
    world.registry.instances.clear()  # its connector is gone: a registration removes the files first
    base = repo.dir.parents[2]
    name = str(repo.dir.relative_to(base))
    assert budget.read_summary(base, store._physical_of)[name] > 0
    started, go, destroyed = threading.Event(), threading.Event(), threading.Event()
    real = store.Repo.destroy

    def destroy(self, *args):
        started.set()
        assert go.wait(10)
        out = real(self, *args)
        destroyed.set()
        return out

    monkeypatch.setattr(store.Repo, "destroy", destroy)
    async with _local_client(world) as client:
        with _flock_held(base / budget.STORE_LOCK):
            put = asyncio.create_task(client.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"}))
            assert await until(started.is_set)
            put.cancel()
            await asyncio.sleep(0)
            go.set()
            assert await until(destroyed.is_set)
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(put, 20)
    assert await until(lambda: name not in budget.read_summary(base, store._physical_of))


async def test_a_late_removal_does_not_forget_a_repository_registered_since(world, monkeypatch):
    """A redelivered deletion event finds no folder; the key is registered and filled before it gets to forget the repository."""
    repo = store.Repo("org1", "u1", KEY)
    base = repo.dir.parents[2]
    looked, go = threading.Event(), threading.Event()
    real_forget = store.Repo.forget_removed

    def slow_forget(self):
        looked.set()
        assert go.wait(20)
        real_forget(self)

    monkeypatch.setattr(store.Repo, "forget_removed", slow_forget)
    config = SimpleNamespace(get_config=AsyncMock(return_value={"sync": {store.REPO_KEY: KEY}}))
    late = asyncio.create_task(cleanup.remove_mirror(config, logging.getLogger("t"), "org1", "u1", "c-old"))
    assert await until(looked.is_set)
    await asyncio.to_thread(_pushed, world, KEY)
    name = str(repo.dir.relative_to(base))
    before = budget.read_summary(base, store._physical_of)[name]
    with store._builds_guard:
        store._orphans[str(repo.dir)] = []
    go.set()
    assert await late is True
    assert budget.read_summary(base, store._physical_of).get(name) == before
    assert store._orphans.pop(str(repo.dir), None) == []


async def test_a_delete_that_waits_across_an_org_purge_leaves_no_folder_behind(world, monkeypatch):
    import httpx

    store.Repo("org1", "u1", KEY).save_meta(name="x", connectorId=None)
    org = store.Repo("org1", "u1", KEY).dir.parent.parent
    waiting, real_flock = threading.Event(), fcntl.flock

    def flock(fd, operation):
        try:
            return real_flock(fd, operation)
        except BlockingIOError:
            waiting.set()
            raise

    with _busy_lock(monkeypatch, "registration"):
        monkeypatch.setattr(store, "REGISTRATION_LOCK_WAIT_SECONDS", 10)
        monkeypatch.setattr(fcntl, "flock", flock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://t") as client:
            delete = asyncio.create_task(client.delete(f"/api/v1/local-repos/{KEY}"))
            assert await until(waiting.is_set)
            store.remove_org_dir("org1")
            r = await delete
    assert r.status_code == 202, r.text
    assert not org.exists()


def _refuses_a_second_delete(world):
    """As the connectors router does for a connector that is already being deleted."""
    async def delete(connector_id, request, graph):
        raise HTTPException(status_code=409, detail="Connector deletion is already in progress")

    local_repos.delete_connector_instance.side_effect = delete


def test_a_delete_of_a_repository_whose_connector_is_being_deleted_answers_as_the_first_did(world):
    _pushed(world, KEY)
    connector_id = world.c.put(f"/api/v1/local-repos/{KEY}", json={}).json()["connectorId"]
    world.registry.instances[connector_id]["status"] = "DELETING"
    _refuses_a_second_delete(world)
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == 202 and r.json() == {"repoKey": KEY, "state": "deleting"}, r.text
    local_repos.delete_connector_instance.assert_not_awaited()
    assert store.Repo("org1", "u1", KEY).exists()  # the deletion's event removes them


@pytest.mark.parametrize(("status", "answer"), [("DELETING", 202), (None, 409)])
def test_a_delete_refused_with_409_is_accepted_only_when_the_connector_is_now_being_deleted(world, status, answer):
    """Two DELETEs can both read the connector before either marks it; any other 409 (the connector is in use) stays."""
    _pushed(world, KEY)
    connector_id = world.c.put(f"/api/v1/local-repos/{KEY}", json={}).json()["connectorId"]

    async def delete(cid, request, graph):
        world.registry.instances[cid]["status"] = status
        raise HTTPException(status_code=409, detail="refused")

    local_repos.delete_connector_instance.side_effect = delete
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == answer, r.text
    assert store.Repo("org1", "u1", KEY).exists() and connector_id in world.registry.instances


@pytest.mark.parametrize("busy", [None, "registration"])
def test_a_delete_refused_with_409_for_a_connector_that_is_gone_by_then_removes_the_files(world, monkeypatch, busy):
    _pushed(world, KEY)

    async def delete(cid, request, graph):
        del world.registry.instances[cid]
        raise HTTPException(status_code=409, detail="Connector deletion is already in progress")

    local_repos.delete_connector_instance.side_effect = delete
    with _busy_lock(monkeypatch, busy) if busy else contextlib.nullcontext():
        r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    if busy:  # no event is left to come for it: retry
        _assert_busy(r)
    else:
        assert r.status_code == 202, r.text
    assert store.Repo("org1", "u1", KEY).exists() is bool(busy)


async def test_a_delete_of_a_repository_that_has_its_connector_goes_ahead_while_a_put_of_it_runs(world, monkeypatch):
    """The connector's deletion is not held back by the registration lock; the removal of the files is."""
    import httpx

    _pushed(world, KEY)
    next(iter(world.registry.instances.values()))["isActive"] = False  # this PUT turns it on, holding the lock
    turning_on, finish, deleting = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_toggle(connector_id, request, graph):
        turning_on.set()
        await finish.wait()

    async def delete(cid, request, graph):
        deleting.set()

    monkeypatch.setattr(local_repos, "toggle_connector_instance", slow_toggle)
    local_repos.delete_connector_instance.side_effect = delete
    url = f"/api/v1/local-repos/{KEY}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://t") as client:
        put = asyncio.create_task(client.put(url, json={"name": "shop"}))
        assert await until(turning_on.is_set)
        removal = asyncio.create_task(client.delete(url))
        assert await until(deleting.is_set)
        assert store.Repo("org1", "u1", KEY).exists() and not removal.done()
        finish.set()
        assert (await put).status_code in (200, 404)  # 404 when the files went before it read the status it answers with
        assert (await removal).status_code == 202
    assert not store.Repo("org1", "u1", KEY).dir.exists()


class _ConnectorNodes:
    """The graph writes a connector's delete request makes, over the registry's instances."""

    def __init__(self, registry) -> None:
        self.registry = registry

    async def update_nodes_if(self, collection, updates, conditions):
        for cid, fields in updates.items():
            self.registry.instances[cid].update(fields)
        return list(updates)

    async def update_node_fields_if_match(self, cid, collection, fields, match):
        if all(self.registry.instances[cid].get(k) == v for k, v in match.items()):
            self.registry.instances[cid].update(fields)

    async def get_document(self, cid, collection, **kwargs):
        return self.registry.instances.get(cid)


@pytest.mark.parametrize("second_reads", ["the mark", "the status from before the mark"])
async def test_a_second_delete_removes_no_file_of_a_deletion_that_then_fails(world, monkeypatch, second_reads):
    """A connector is marked DELETING before its deletion is recorded, and unmarked when it cannot be: until then nothing has
    decided that it goes. The mark and its removal are the connectors service's own (``request_connector_delete``)."""
    import httpx

    from app.connectors.services import connector_delete_request

    _pushed(world, KEY)
    repo = store.Repo("org1", "u1", KEY)
    ((connector_id, instance),) = world.registry.instances.items()
    instance["type"] = "Local Repository"
    nodes, recording, fail = _ConnectorNodes(world.registry), asyncio.Event(), asyncio.Event()

    async def record(*args, **kwargs):
        recording.set()
        await fail.wait()
        raise ConnectionError("store down")

    monkeypatch.setattr(connector_delete_request, "record_pending_storage_release", record)

    async def delete(cid, request, graph):
        if not await connector_delete_request.request_connector_delete(
            nodes, AsyncMock(), "org1", cid, dict(world.registry.instances[cid]), config_service=None, actor="u1", logger=logging.getLogger("t"),
        ):
            raise HTTPException(status_code=409, detail="Connector deletion is already in progress")

    local_repos.delete_connector_instance.side_effect = delete
    if second_reads != "the mark":
        real_get, stale = world.registry.get_connector_instance, dict(instance)
        reads = []

        async def get(connector_id, **kwargs):
            reads.append(connector_id)
            return dict(stale) if len(reads) == 2 else await real_get(connector_id, **kwargs)  # the second DELETE's first read came before the mark

        world.registry.get_connector_instance = get
    url = f"/api/v1/local-repos/{KEY}"
    transport = httpx.ASGITransport(app=world.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        first = asyncio.create_task(client.delete(url))
        assert await until(lambda: recording.is_set() or first.done())
        assert not first.done(), f"the first DELETE ended before it recorded the deletion: {first.result().status_code}"
        second = await client.delete(url)
        assert second.status_code == 202 and second.json() == {"repoKey": KEY, "state": "deleting"}, second.text
        fail.set()
        assert (await first).status_code == 500
    assert instance["status"] is None and connector_id in world.registry.instances  # the connector was kept
    assert repo.exists() and repo.file_count() == 1  # so are its files


@pytest.mark.parametrize("meanwhile", ["DELETING", "gone"])
@pytest.mark.parametrize("status", [403, 404, 500])
def test_a_failure_of_the_connectors_delete_other_than_409_is_passed_on(world, status, meanwhile):
    """Only a 409 can mean that another request is deleting it; any other failure is the answer, whatever became of the connector."""
    _pushed(world, KEY)

    async def delete(cid, request, graph):
        if meanwhile == "gone":
            del world.registry.instances[cid]
        else:
            world.registry.instances[cid]["status"] = meanwhile
        raise HTTPException(status_code=status, detail="failed")

    local_repos.delete_connector_instance.side_effect = delete
    r = world.c.delete(f"/api/v1/local-repos/{KEY}")
    assert r.status_code == status and r.json() == {"detail": "failed"}, r.text
    assert store.Repo("org1", "u1", KEY).exists()


def test_the_openapi_delete_of_a_repository_declares_the_busy_503() -> None:
    refused = _load_spec()["paths"]["/local-repos/{repoKey}"]["delete"]["responses"]["503"]
    assert "repository_busy" in refused["description"] and "Retry-After" in refused["headers"]
    assert refused["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/LocalRepoRefusal"}
