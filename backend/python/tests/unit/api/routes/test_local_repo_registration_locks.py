"""A first registration of a repository key against what another server process on the same store does with the key meanwhile.

Two long-lived processes (``spawn``: no lock or descriptor is inherited) serve the tests of this module in turn, with the route, the store and the
deletion cleanup unpatched; the connector registry, the graph and the sync are fakes whose records are files in one folder, so both see the same
connectors. The first process is stopped at a chosen step of its registration and let go once the second has finished or met a held file lock:
no test depends on how long anything takes.
"""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import multiprocessing
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.routes import local_repos
from app.connectors.sources.local_repo import cleanup, store
from app.core.org_context import OrgContext, set_request_context

KEY = "repo-key-0001"
URL = f"/api/v1/local-repos/{KEY}"
EARLIER = "c-earlier"
STARTUP = 120  # a process imports the service before it can answer; this is fixture time
PER_TEST = 25  # all of one test's waits together, inside the per-test limit; each ends as soon as its event is set


# ------------------------------------------------------------------------------------------- what the processes share
def _record(shared: Path, cid: str) -> Path:
    return shared / f"connector-{cid}.json"


def _add_connector(shared: Path, cid: str) -> None:
    _record(shared, cid).write_text(json.dumps({"createdBy": "u1", "status": None, "isActive": True}), "utf-8")


def _connector(shared: Path, cid: str):
    try:
        return json.loads(_record(shared, cid).read_text("utf-8"))
    except FileNotFoundError:
        return None


def _made(shared: Path) -> list[str]:
    return sorted(p.stem.removeprefix("made-") for p in shared.glob("made-*"))


def _deleted(shared: Path) -> list[str]:
    return sorted(p.stem.removeprefix("deleted-") for p in shared.glob("deleted-*"))


# ------------------------------------------------------------------------------------------- one server process
def _serve(command: dict, paused, release, settled, out_of_time: float) -> None:
    """The process's loop. Its patches live as long as it does; ``command`` is what the current order reads them for."""

    def stop() -> None:
        paused.set()
        if not release.wait(out_of_time):
            raise TimeoutError("never released")

    real_flock, real_write = fcntl.flock, store.Repo._write_json

    def flock(fd, operation):
        try:
            return real_flock(fd, operation)
        except BlockingIOError:
            settled.set()
            raise

    def write_json(self, name, data, **kwargs):
        if name == "repo.json" and command.get("stop_at") == "marker":
            command.pop("stop_at")
            stop()
        return real_write(self, name, data, **kwargs)

    async def create(request: Request, graph):
        if command.get("stop_at") == "create":
            command.pop("stop_at")
            await asyncio.to_thread(stop)
        cid = f"c-{uuid.uuid4().hex[:8]}"
        _add_connector(command["shared"], cid)
        (command["shared"] / f"made-{cid}").touch()
        return {"connector": {"connectorId": cid}}

    async def delete(cid, request, graph):
        if command.get("stop_at") == "delete":
            command.pop("stop_at")
            await asyncio.to_thread(stop)
        _record(command["shared"], cid).unlink(missing_ok=True)
        (command["shared"] / f"deleted-{cid}").touch()

    class Registry:
        async def get_connector_instance(self, connector_id, user_id, org_id, is_admin):
            return _connector(command["shared"], connector_id)

    graph = SimpleNamespace(get_connector_stats=AsyncMock(return_value={"data": {"stats": {"total": 0, "indexingStatus": {}}}}),
                            get_document=AsyncMock(side_effect=lambda cid, coll, **kw: _connector(command["shared"], cid)),
                            get_documents_paginated=AsyncMock(return_value=[]))
    fcntl.flock, store.Repo._write_json = flock, write_json
    local_repos.create_connector_instance = create
    local_repos.delete_connector_instance = delete
    local_repos.toggle_connector_instance = AsyncMock()
    local_repos.update_connector_instance_name = AsyncMock()
    local_repos.get_graph_provider = AsyncMock(return_value=graph)
    local_repos.get_dispatcher = lambda: SimpleNamespace(submit=AsyncMock(), is_running=AsyncMock(return_value=False))
    app = FastAPI()
    app.state.connector_registry, app.state.graph_provider = Registry(), graph

    @app.middleware("http")
    async def identify(request: Request, call_next):
        request.state.user = {"userId": "u1", "orgId": "org1", "isOAuth": False, "oauthScopes": []}
        set_request_context(OrgContext(org_id="org1", user_id="u1", kind="user", source="jwt", request_id="t"))
        return await call_next(request)

    app.include_router(local_repos.router)
    client = TestClient(app, raise_server_exceptions=False)

    def run(action: str) -> tuple:
        if action == "event":  # what the deletion event of an earlier connector of the key runs
            config = SimpleNamespace(get_config=AsyncMock(return_value={"sync": {store.REPO_KEY: KEY}}))
            return asyncio.run(cleanup.remove_mirror(config, logging.getLogger("t"), "org1", "u1", EARLIER)), ""
        if action == "put":
            r = client.put(URL, json={"name": "shop"})
        elif action == "put-another-key":
            r = client.put("/api/v1/local-repos/repo-key-0002", json={"name": "other"})
        else:
            r = client.delete(URL)
        return r.status_code, r.text

    return run


def _server_process(pipe, paused, release, settled) -> None:
    command: dict = {}
    run = _serve(command, paused, release, settled, out_of_time=PER_TEST)
    pipe.send("ready")
    while (order := pipe.recv()) is not None:
        action, stop_at, shared, env = order
        os.environ.update(env)
        command.clear()
        command.update(shared=Path(shared), stop_at=stop_at)
        try:
            answer = run(action)
        except BaseException as exc:  # told to the test, not left to hang it
            answer = ("raised", repr(exc))
        settled.set()
        pipe.send(answer)


class _Server:
    def __init__(self, ctx) -> None:
        self.pipe, far = ctx.Pipe()
        self.paused, self.release, self.settled = ctx.Event(), ctx.Event(), ctx.Event()
        self.process = ctx.Process(target=_server_process, args=(far, self.paused, self.release, self.settled), daemon=True)
        self.process.start()
        self.ready = self.busy = False

    def wait_until_ready(self) -> None:
        if not self.ready:
            assert self.pipe.poll(STARTUP) and self.pipe.recv() == "ready", "a server process did not start"
            self.ready = True

    def stop(self) -> None:  # only the process this object started
        if self.process.is_alive() and not self.busy:
            self.pipe.send(None)
            self.process.join(10)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(10)


@pytest.fixture(scope="module")
def pool():
    ctx = multiprocessing.get_context("spawn")
    servers = [_Server(ctx), _Server(ctx)]
    for server in servers:
        server.wait_until_ready()
    yield SimpleNamespace(ctx=ctx, servers=servers)
    for server in servers:
        server.stop()


@pytest.fixture
def world(pool, tmp_path, monkeypatch):
    """One store folder and one folder of connector records for this test, and the two server processes."""
    base, shared = tmp_path / "store", tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setenv(store.BASE_ENV, str(base))
    deadline = time.monotonic() + PER_TEST

    def left() -> float:
        return max(0.0, deadline - time.monotonic())

    def order(index: int, action: str, stop_at: str | None = None):
        server = pool.servers[index]
        for event in (server.paused, server.release, server.settled):
            event.clear()
        env = {k: v for k, v in os.environ.items() if k.startswith("PIPESHUB_LOCAL_REPO")}
        env.setdefault("PIPESHUB_LOCAL_REPO_MAX_REPOS_PER_USER", "")
        server.busy = True
        server.pipe.send((action, stop_at, str(shared), env))
        return server

    def answer(server):
        assert server.pipe.poll(left()), "a server process did not answer"
        server.busy = False
        return server.pipe.recv()

    yield SimpleNamespace(shared=shared, order=order, answer=answer, left=left, repo=lambda: store.Repo("org1", "u1", KEY))
    for i, server in enumerate(pool.servers):
        if server.busy:  # a failed test left it mid-order: a fresh one for the next
            server.release.set()
            server.stop()
            pool.servers[i] = _Server(pool.ctx)
            pool.servers[i].wait_until_ready()


def _while_a_registration_is_stopped(world, step: str, action: str):
    """Run ``action`` in the second process while a first registration in the first is stopped at ``step``; both answers."""
    first = world.order(0, "put", stop_at=step)
    assert first.paused.wait(world.left()), "the registration never reached its step"
    second = world.order(1, action)
    assert second.settled.wait(world.left()), "the second process neither finished nor met a held lock"
    first.release.set()
    return world.answer(first), world.answer(second)


def _one_registration_stands(world, first) -> str:
    assert first[0] == 201, first
    made = _made(world.shared)
    assert len(made) == 1 and _deleted(world.shared) == [], (made, _deleted(world.shared))
    repo = world.repo()
    assert repo.exists() and repo.meta()["connectorId"] == made[0]
    return made[0]


# ------------------------------------------------------------------------------------------- the tests
@pytest.mark.parametrize("step", ["marker", "create"])
def test_two_processes_that_register_one_new_key_make_one_connector(world, step):
    first, second = _while_a_registration_is_stopped(world, step, "put")
    connector_id = _one_registration_stands(world, first)
    assert second[0] == 200 and json.loads(second[1])["connectorId"] == connector_id, second


def test_the_deletion_event_of_an_earlier_connector_leaves_a_first_registration_under_way_in_another_process(world):
    first, second = _while_a_registration_is_stopped(world, "marker", "event")
    _one_registration_stands(world, first)
    assert second[0] is True, second


def test_a_delete_of_an_earlier_registration_leaves_a_first_registration_under_way_in_another_process(world):
    """The DELETE has read the earlier connector and deleted it; its folder is then removed by that connector's event, and the key is being
    registered for the first time again when the DELETE comes to remove the folder."""
    _add_connector(world.shared, EARLIER)
    world.repo().save_meta(name="shop", connectorId=EARLIER)
    deleter = world.order(1, "delete", stop_at="delete")
    assert deleter.paused.wait(world.left())
    assert world.repo().destroy(EARLIER) is True
    register = world.order(0, "put", stop_at="marker")
    assert register.paused.wait(world.left())
    deleter.release.set()
    assert deleter.settled.wait(world.left())
    register.release.set()
    first, second = world.answer(register), world.answer(deleter)
    assert first[0] == 201, first
    assert second[0] == 202, second
    (made,) = _made(world.shared)
    assert _deleted(world.shared) == [EARLIER] and world.repo().meta()["connectorId"] == made


def test_a_delete_in_another_process_leaves_a_registration_that_is_making_its_connector(world):
    first, second = _while_a_registration_is_stopped(world, "create", "delete")
    _one_registration_stands(world, first)
    assert second[0] == 202, second


def test_two_processes_cannot_both_take_the_last_repository_slot(world, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_REPOS_PER_USER", "1")
    first, second = _while_a_registration_is_stopped(world, "marker", "put-another-key")
    assert sorted([first[0], second[0]]) == [201, 409], (first, second)
    assert len(_made(world.shared)) == 1


def test_the_processes_of_these_tests_share_one_store(world):
    """What the others stand on: a server process writes into the folder the test reads. It holds without any registration lock too."""
    assert world.answer(world.order(0, "put"))[0] == 201
    assert world.repo().exists() and os.environ[store.BASE_ENV] in str(world.repo().dir)
