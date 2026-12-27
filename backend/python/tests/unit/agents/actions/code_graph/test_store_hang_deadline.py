"""A graph store that hangs (accepts, never answers) gets a 503 + Retry-After at the code-graph deadline, not silence.

A failing store raises and is answered at once; a hung one never returns, so only a deadline ends the wait. The fake's
reads named in ``hung`` wait forever, as a paused Neo4j, ArangoDB or PostgreSQL does. ``CODE_GRAPH_DEADLINE_SECONDS``
sets the deadline (0 turns it off). Every call here is wrapped in a 5 s guard, so a missing deadline fails the test
instead of hanging it.
"""
import asyncio
import logging
import time

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from app.api.routes import code_graph as routes
from app.utils.store_deadline import store_timeout
from tests.support.log_capture import failure_line

from .conftest import ORG, USER
from .test_external_access import Repos, _Container
from .test_repo_identity import BLOBS, MAIN

DEADLINE_S = 0.3
GUARD_S = 5.0


class Hangs(Repos):
    """``Repos`` whose reads named in ``hung`` never answer; ``slow_s`` delays every connector listing."""

    def __init__(self, *hung: str, slow_s: float = 0.0) -> None:
        super().__init__()
        self.hung = frozenset(hung)
        self.slow_s = slow_s
        self.cancelled: list[str] = []

    async def _maybe_hang(self, name: str) -> None:
        if name in self.hung:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.append(name)
                raise

    async def get_user_connector_instances(self, *a, **k) -> list[dict]:
        await self._maybe_hang("get_user_connector_instances")
        await asyncio.sleep(self.slow_s)
        names = ("collection", "user_id", "org_id", "team_scope", "personal_scope")
        return await super().get_user_connector_instances(*a[:5], **{n: v for n, v in k.items() if n in names})

    async def get_document(self, *a, **k) -> dict | None:
        await self._maybe_hang("get_document")
        return await super().get_document(*a, **k)


def _app(graph, container=None) -> FastAPI:
    app = FastAPI()
    app.container = container or _Container(graph)

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        request.state.user = {"orgId": ORG, "userId": USER}
        return await call_next(request)

    app.include_router(routes.router, prefix="/api/v1")
    return app


async def _call(graph, method: str, path: str, **kw) -> tuple[httpx.Response, float]:
    transport = httpx.ASGITransport(app=_app(graph))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        started = time.monotonic()
        try:
            res = await asyncio.wait_for(client.request(method, f"/api/v1/code-graph{path}", **kw), GUARD_S)
        except TimeoutError:
            pytest.fail(f"{path}: no answer in {GUARD_S} s with the store hung (no deadline)")
        return res, time.monotonic() - started


def _is_try_again(res: httpx.Response, took: float) -> None:
    assert res.status_code == 503, (res.status_code, res.text)
    assert res.headers.get("Retry-After") == "5"
    assert res.json() == {"error": "graph unavailable"}
    assert took < DEADLINE_S + 1.0, took


@pytest.fixture
def deadline(monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: BLOBS)


async def test_repos_answers_503_at_the_deadline_when_the_store_hangs(deadline) -> None:
    _is_try_again(*await _call(Hangs("get_user_connector_instances"), "GET", "/repos"))


async def test_a_tool_answers_503_when_the_store_hangs_while_resolving_the_repo(deadline) -> None:
    _is_try_again(*await _call(Hangs("get_user_connector_instances"), "POST", "/read",
                               json={"repo": "acme/admin", "file_path": MAIN}))


async def test_a_tool_answers_503_when_the_store_hangs_after_the_repo_resolved(deadline) -> None:
    graph = Hangs("get_document")
    _is_try_again(*await _call(graph, "POST", "/read", json={"repo": "acme/admin", "file_path": MAIN}))


async def test_the_hung_read_is_cancelled_by_the_time_the_503_is_sent(deadline) -> None:
    """An answered but still running read would hold a task and a store connection per call while the store hangs."""
    graph = Hangs("get_user_connector_instances")
    _is_try_again(*await _call(graph, "GET", "/repos"))
    assert graph.cancelled == ["get_user_connector_instances"]


# One minimal valid call per code-graph route. A route added without an entry fails the coverage test below.
ROUTE_CALLS: dict[tuple[str, str], dict] = {
    ("GET", "/repos"): {},
    ("POST", "/query"): {"select": "functions"},
    ("POST", "/neighbours"): {"file_path": MAIN},
    ("POST", "/read"): {"file_path": MAIN},
    ("POST", "/path"): {"file_path_a": MAIN, "qualified_name_a": "a", "file_path_b": MAIN, "qualified_name_b": "b"},
    ("POST", "/search"): {"pattern": "main"},
    ("POST", "/semantic-search"): {"query": "main"},
    ("POST", "/outline"): {"file_path": MAIN},
    ("POST", "/impact"): {"file_path": MAIN},
    ("POST", "/impact-of-diff"): {"patch": "--- a/x\n+++ b/x\n"},
    ("POST", "/history"): {"file_path": MAIN},
    ("POST", "/entry-points"): {},
}


def test_every_code_graph_route_has_a_deadline_case() -> None:
    served = {(m, r.path.removeprefix(routes.router.prefix)) for r in routes.router.routes for m in r.methods}
    assert served == set(ROUTE_CALLS)


@pytest.mark.parametrize(("method", "path", "body"), [
    *((m, p, b) for (m, p), b in ROUTE_CALLS.items()),
    ("POST", "/read", {"record_id": "r-1"}),
], ids=[*(f"{m} {p}" for m, p in ROUTE_CALLS), "POST /read record_id"])
async def test_every_route_answers_503_at_the_deadline_when_the_store_hangs(
    deadline, caplog, method: str, path: str, body: dict,
) -> None:
    caplog.set_level(logging.WARNING)
    kw = {} if method == "GET" else {"json": {"repo": "acme/admin", **body}}
    _is_try_again(*await _call(Hangs("get_user_connector_instances"), method, path, **kw))
    event = "code_graph.repo_listing_deadline_exceeded" if path == "/repos" else "code_graph.tool_deadline_exceeded"
    failure_line(caplog.records, event, "timeout", logging.WARNING)


async def test_the_next_call_after_a_hang_is_answered_normally(deadline) -> None:
    graph = Hangs("get_user_connector_instances")
    _is_try_again(*await _call(graph, "GET", "/repos"))
    graph.hung = frozenset()
    res, _took = await _call(graph, "GET", "/repos")
    assert res.status_code == 200 and res.json()["repos"], res.text


async def test_a_slow_store_inside_the_deadline_still_answers(monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", "2")
    res, took = await _call(Hangs(slow_s=0.4), "GET", "/repos")
    assert res.status_code == 200 and res.json()["repos"], res.text
    assert took >= 0.4


async def test_deadline_zero_turns_it_off(monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", "0")
    res, _took = await _call(Hangs(slow_s=0.6), "GET", "/repos")
    assert res.status_code == 200 and res.json()["repos"], res.text


async def test_the_deadline_is_logged_once_without_text(deadline, caplog) -> None:
    caplog.set_level(logging.WARNING)
    _is_try_again(*await _call(Hangs("get_user_connector_instances"), "GET", "/repos"))
    fields = failure_line(caplog.records, "code_graph.repo_listing_deadline_exceeded", "timeout", logging.WARNING)
    assert fields.get("deadline_s") == DEADLINE_S, fields
    caplog.clear()
    _is_try_again(*await _call(Hangs("get_document"), "POST", "/read", json={"repo": "acme/admin", "file_path": MAIN}))
    failure_line(caplog.records, "code_graph.tool_deadline_exceeded", "timeout", logging.WARNING)


class _Records(Repos):
    """``Repos`` that records the server-side limit its reads would send (``store_timeout``)."""

    def __init__(self) -> None:
        super().__init__()
        self.limits: list[float | None] = []

    async def get_user_connector_instances(self, *a, **k) -> list[dict]:
        self.limits.append(store_timeout(None))
        names = ("collection", "user_id", "org_id", "team_scope", "personal_scope")
        return await super().get_user_connector_instances(*a[:5], **{n: v for n, v in k.items() if n in names})


async def test_the_store_limit_ends_a_grace_after_the_route_answers(deadline) -> None:
    """The store's own limit is a backstop: past the guard (so the guard answers, not a store timeout some read would
    turn into "none"), and at most a grace past it (so the store stops the work soon after the answer)."""
    graph = _Records()
    for method, path, kw in (("GET", "/repos", {}), ("POST", "/read", {"json": {"repo": "acme/admin", "file_path": MAIN}})):
        graph.limits.clear()
        res, _took = await _call(graph, method, path, **kw)
        assert res.status_code == 200, res.text
        assert graph.limits, path
        for limit in graph.limits:
            # 1 s grace, written out: a grace read from the module would move with a wrong constant.
            assert limit is not None and DEADLINE_S < limit <= DEADLINE_S + 1.1, (path, limit)


async def test_no_store_limit_when_the_deadline_is_off(monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", "0")
    graph = _Records()
    res, _took = await _call(graph, "GET", "/repos")
    assert res.status_code == 200 and graph.limits == [None], (res.text, graph.limits)


class _ProviderTimesOut(_Container):
    async def graph_provider(self):  # noqa: ANN202
        raise TimeoutError("a step's own timeout")


async def test_a_steps_own_timeout_is_not_the_deadline(deadline, caplog) -> None:
    """Only the guard's expiry is the deadline 503; any other TimeoutError stays what the route makes of it."""
    caplog.set_level(logging.WARNING)
    transport = httpx.ASGITransport(app=_app(None, _ProviderTimesOut(Repos())))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        for method, path, kw in (("GET", "/repos", {}),
                                 ("POST", "/read", {"json": {"repo": "acme/admin", "file_path": MAIN}})):
            with pytest.raises(TimeoutError, match="own timeout"):
                await client.request(method, f"/api/v1/code-graph{path}", **kw)
    assert not [r for r in caplog.records if r.getMessage().endswith("_deadline_exceeded")]
