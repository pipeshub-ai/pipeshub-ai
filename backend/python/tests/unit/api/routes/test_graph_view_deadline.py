"""A graph store that hangs (accepts, never answers) gets the explorer's 503 + Retry-After at GRAPH_VIEW_DEADLINE_SECONDS
on every /graph/* route, as the code-graph routes do at theirs.

Every call is wrapped in a GUARD_S guard, so a missing deadline fails the test instead of hanging it.
"""
import asyncio
import logging
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from app.api import connection_limit
from app.api.routes import graph_view as gv_routes
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.featureflag.config.config import CONFIG
from app.utils.store_deadline import store_timeout
from tests.support.config_service import FakeConfigurationService
from tests.support.log_capture import failure_line
from tests.unit.agents.actions.code_graph.conftest import ORG
from tests.unit.api.routes.test_graph_view_routes import CODE_BODIES
from tests.unit.modules.graph_view.world import World, _Container, personas

DEADLINE_S = 1.0
LATE_S = 0.5  # a guard that fires later than this past its deadline fails
GUARD_S = 5.0


class Hang:
    """Records the hung read's cancellation, so a test can tell an answered-but-still-running read from a cancelled one."""

    def __init__(self) -> None:
        self.cancelled = 0

    async def __call__(self, *a: object, **k: object) -> object:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


async def send(app: FastAPI, method: str, path: str, **kw: object) -> tuple[httpx.Response, float]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        started = time.monotonic()
        try:
            res = await asyncio.wait_for(client.request(method, path, **kw), GUARD_S)
        except TimeoutError:
            pytest.fail(f"{path}: no answer in {GUARD_S} s with the store hung (no deadline)")
        return res, time.monotonic() - started


def _app(graph: World) -> FastAPI:
    app = FastAPI()
    app.container = _Container(graph, FakeConfigurationService(flags={CONFIG.ENABLE_KNOWLEDGE_GRAPH_VIEW: True}))

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = {"orgId": ORG, "userId": "bob"}
        return await call_next(request)

    app.include_router(gv_routes.router, prefix="/api/v1")
    return app


def _is_the_deadline_503(res: httpx.Response, took: float, hang: Hang, caplog: pytest.LogCaptureFixture, path: str) -> None:
    assert (res.status_code, res.headers.get("Retry-After"), res.json()) == (503, "5", {"detail": gv_routes.UNAVAILABLE})
    assert res.headers["cache-control"] == "private, no-store"
    assert DEADLINE_S <= took < DEADLINE_S + LATE_S, took
    assert hang.cancelled == 1  # not left running against the store
    fields = failure_line(caplog.records, "graph_view.deadline_exceeded", "timeout", logging.WARNING)
    assert (fields.get("operation"), fields.get("deadline_s")) == (path.replace("-", "_"), DEADLINE_S), fields


@pytest.fixture
def outcomes(monkeypatch) -> list[str]:
    """The ``graph_view.request.completed`` outcomes the requests emitted."""
    seen: list[str] = []
    emit = gv_routes.platform_events.emit

    def record(name: str, **fields: object) -> None:
        if name == "graph_view.request.completed":
            seen.append(str(fields["outcome"]))
        emit(name, **fields)
    monkeypatch.setattr(gv_routes.platform_events, "emit", record)
    return seen


def test_every_graph_route_has_a_deadline_case() -> None:
    served = {r.path.removeprefix(gv_routes.router.prefix).lstrip("/") for r in gv_routes.router.routes}
    assert served == set(CODE_BODIES)


@pytest.mark.parametrize("path", CODE_BODIES)
async def test_a_hang_before_the_read_itself_answers_503_at_the_deadline(monkeypatch, caplog, outcomes, path: str) -> None:
    """The setup reads (the Labs switch, the entity store) are inside the deadline too."""
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", str(DEADLINE_S))
    hang = Hang()
    monkeypatch.setattr(gv_routes, "is_knowledge_graph_view_enabled", hang)
    monkeypatch.setattr(gv_routes, "load_entity_vector_store", AsyncMock(return_value=None))
    res, took = await send(_app(World(personas())), "POST", f"/api/v1/graph/{path}", json=CODE_BODIES[path])
    _is_the_deadline_503(res, took, hang, caplog, path)
    assert outcomes == ["unavailable"]  # the deadline is an outage, no label of its own


@pytest.mark.parametrize("path", ["expand", "revalidate", "path"])
async def test_a_hung_store_read_answers_503_with_retry_after_at_the_deadline(monkeypatch, caplog, path: str) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", str(DEADLINE_S))
    graph, hang = World(personas()), Hang()
    graph.filter_accessible_record_ids = hang  # the permission read every code read makes first
    res, took = await send(_app(graph), "POST", f"/api/v1/graph/{path}", json=CODE_BODIES[path])
    _is_the_deadline_503(res, took, hang, caplog, path)


async def test_a_steps_own_timeout_is_not_the_deadline(monkeypatch, caplog) -> None:
    """Only the guard's expiry is logged as the deadline; another TimeoutError is an ordinary failure (the ERROR line)."""
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", str(DEADLINE_S))
    graph = World(personas())
    graph.fail_access = TimeoutError("own timeout")
    res, _ = await send(_app(graph), "POST", "/api/v1/graph/expand", json=CODE_BODIES["expand"])
    assert (res.status_code, res.headers.get("Retry-After")) == (503, "5")
    assert not [r for r in caplog.records if "deadline_exceeded" in r.getMessage()]
    assert [r.levelno for r in caplog.records if r.getMessage() == "graph view expand failed: TimeoutError"] == [logging.ERROR]


async def test_every_other_503_of_the_router_carries_retry_after_too(caplog) -> None:
    graph = World(personas())
    graph.fail_access = ConnectionError("store down")
    res, _ = await send(_app(graph), "POST", "/api/v1/graph/expand", json=CODE_BODIES["expand"])
    assert (res.status_code, res.headers.get("Retry-After"), res.json()) == (503, "5", {"detail": gv_routes.UNAVAILABLE})


async def test_the_connection_limit_checks_503_carries_retry_after_and_counts_as_unavailable(monkeypatch, outcomes) -> None:
    """The limit check raises its own HTTPException 503 when it cannot answer; it is retried like any other outage."""
    async def down(*a: object, **k: object) -> object:
        raise PermissionVerificationUnavailableError()
    monkeypatch.setattr(connection_limit, "outside_connection", down)
    res, _ = await send(_app(World(personas())), "POST", "/api/v1/graph/expand", json=CODE_BODIES["expand"])
    assert (res.status_code, res.headers.get("Retry-After")) == (503, "5"), res.text
    assert outcomes == ["unavailable"]


async def test_a_refusal_is_still_counted_as_refused(monkeypatch, outcomes) -> None:
    monkeypatch.setattr(gv_routes, "is_knowledge_graph_view_enabled", AsyncMock(return_value=False))
    res, _ = await send(_app(World(personas())), "POST", "/api/v1/graph/expand", json=CODE_BODIES["expand"])
    assert res.status_code // 100 == 4 and "Retry-After" not in res.headers, res.text
    assert outcomes == ["refused"]


async def test_the_store_limit_sits_a_grace_after_the_deadline(monkeypatch) -> None:
    monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", "10")
    graph, seen = World(personas()), []
    inner = graph.filter_accessible_record_ids

    async def record(*a: object, **k: object) -> set[str]:
        seen.append(store_timeout(None))
        return await inner(*a, **k)
    graph.filter_accessible_record_ids = record
    res, _ = await send(_app(graph), "POST", "/api/v1/graph/expand", json=CODE_BODIES["expand"])
    assert res.status_code == 200 and seen
    assert all(10 < s <= 11.1 for s in seen), seen  # the 1 s grace written out


async def test_a_read_inside_the_deadline_is_not_cut_and_zero_turns_it_off(monkeypatch) -> None:
    graph = World(personas())
    inner = graph.filter_accessible_record_ids

    async def slow(*a: object, **k: object) -> set[str]:
        await asyncio.sleep(0.5)
        return await inner(*a, **k)
    graph.filter_accessible_record_ids = slow
    for value in ("2", "0"):
        monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", value)
        res, took = await send(_app(graph), "POST", "/api/v1/graph/expand", json=CODE_BODIES["expand"])
        assert res.status_code == 200 and took >= 0.5, (value, res.text)
