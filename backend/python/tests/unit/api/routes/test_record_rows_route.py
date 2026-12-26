"""``POST /api/v1/records/rows``: the route the MCP rows tool calls with the caller's token.

The real router, engine and ``check_access`` body; the graph is ``RowsGraph`` (the permission oracle). The request is
validated and never carries an identity. Every failure is one ``unavailable`` body at the fixed deadline, never a partial
or empty answer. Every listed record goes through ``check_access`` with the request's ``access`` and no row scopes. The
forwarded token needs ``kb:read``. Timing twin: with the deadline
patched small, a crowd under a granted container changes neither the kind nor the time of the answer.
"""

from __future__ import annotations

import json
import logging
import random
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.middlewares.token_policy import AuthTokenType
from app.api.routes import record_rows as route
from app.modules.record_rows import warm
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from tests.permissions.gen.proptest import random_world
from tests.support.bound_org import bound_like_auth
from tests.support.record_rows_checks import oracle_docs
from tests.support.record_rows_world import RowsGraph, with_crowd

if TYPE_CHECKING:
    from httpx import Response
    from starlette.types import ASGIApp, Receive, Scope, Send

WORLD = random_world(random.Random(1))
VIEWER = "u0"


def _users(graph: RowsGraph) -> dict[str, dict[str, Any]]:
    uid, org = graph.ns.id(VIEWER), graph.ns.org
    apps = sorted(graph.apps)
    return {
        "session": {"userId": uid, "orgId": org},
        "pat-kb": {"userId": uid, "orgId": org, "isOAuth": True, "oauthScopes": ["kb:read"]},
        "pat-search": {"userId": uid, "orgId": org, "isOAuth": True, "oauthScopes": ["semantic:read"]},
        "service": {"userId": uid, "orgId": org, "token_type": AuthTokenType.SCOPED.value, "scopes": ["kb:read"]},
        "limited-app": {"userId": uid, "orgId": org, "isOAuth": True, "oauthScopes": ["kb:read"],
                        "knowledgeLimit": {"apps": apps[:1]}},
        "limited-folder": {"userId": uid, "orgId": org, "isOAuth": True, "oauthScopes": ["kb:read"],
                           "knowledgeLimit": {"apps": [], "recordGroups": ["g1"]}},
    }


class _Auth:
    def __init__(self, app: ASGIApp, users: dict[str, dict[str, Any]]) -> None:
        self.app, self.users = app, users

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            name = dict(scope["headers"]).get(b"x-test-user")
            if name is not None:
                user = dict(self.users[name.decode()])
                scope.setdefault("state", {})["user"] = user
                with bound_like_auth(user):
                    await self.app(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _client(graph: RowsGraph, users: dict[str, dict[str, Any]] | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(route.router, prefix="/api/v1")

    async def graph_provider() -> RowsGraph:
        return graph

    config = MagicMock()
    config.get_config = AsyncMock(return_value=None)
    app.container = SimpleNamespace(graph_provider=graph_provider, config_service=lambda: config)
    app.add_middleware(_Auth, users=users or _users(graph))
    return TestClient(app, raise_server_exceptions=False)


def _post(client: TestClient, user: str | None, body: object) -> Response:
    headers = {} if user is None else {"x-test-user": user}
    return client.post("/api/v1/records/rows", json=body, headers=headers)


@pytest.fixture(autouse=True)
def _limit_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests' users carry a connected app's limit under ``knowledgeLimit``; the route reads it through
    ``connection_limit`` as it reads the real claim."""
    monkeypatch.setattr(route, "connection_limit", lambda user: (user or {}).get("knowledgeLimit"))


BAD_BODIES = [
    ([], "a list"),
    ({"orgId": "other"}, "an org id"),
    ({"userId": "other"}, "a user id"),
    ({"filters": {"userId": "other"}}, "a user id in filters"),
    ({"email": "a@b.c"}, "an email"),
    ({"columns": ["recordName", "secret"]}, "an unknown column"),
    ({"columns": ["owner"]}, "a column no extension added"),
    ({"filters": {"owner": "x"}}, "a filter key no extension added"),
    ({"groupBy": ["connector", "mimeType", "origin"]}, "three group keys"),
    ({"groupBy": ["recordName"]}, "a group key that is not one"),
    ({"limit": 201}, "a limit over 200"),
    ({"limit": 0}, "a limit of 0"),
    ({"limit": True}, "a boolean limit"),
    ({"distinct": "record"}, "distinct by record (reserved)"),
    ({"distinct": "x"}, "an unknown distinct"),
    ({"sort": {"column": "webUrl"}}, "a sort column that is not a scalar"),
    ({"sort": {"column": []}}, "a sort column that is a list"),
    ({"sort": {"column": {}}}, "a sort column that is an object"),
    ({"sort": {"column": "updatedAt", "order": "up"}}, "an unknown order"),
    ({"filters": {"apps": "one"}}, "apps that is not a list"),
    ({"filters": {"updatedAfterMs": "2026-01-01"}}, "a date that is not epoch ms"),
    ({"cursor": "not-a-cursor"}, "a malformed cursor"),
]


@pytest.mark.parametrize(("body", "why"), BAD_BODIES, ids=[w for _, w in BAD_BODIES])
def test_the_request_is_validated_and_never_carries_an_identity(body: object, why: str) -> None:
    graph = RowsGraph(WORLD)
    response = _post(_client(graph), "session", body)
    assert response.status_code == 400, why
    assert response.json()["error"] == "invalid"
    assert not any(name.startswith(("check_access", "record_filter_readable", "get_vrid_copies")) for name, _ in graph.calls), \
        "refused before any read"


def test_the_route_takes_the_forwarded_mcp_token_and_needs_kb_read() -> None:
    graph = RowsGraph(WORLD)
    client = _client(graph)
    assert _post(client, None, {}).status_code == 401
    assert _post(client, "pat-search", {}).status_code == 403, "an OAuth token without kb:read"
    assert _post(client, "service", {}).status_code == 403, "a service token"
    ok = _post(client, "pat-kb", {"groupBy": ["connector"]})
    assert ok.status_code == 200
    assert ok.json()["total"] == len(oracle_docs(graph, VIEWER, {}))
    assert _post(client, "session", {}).json()["total"] == ok.json()["total"], "a session reads the same"


def test_a_connected_app_reads_only_the_connectors_its_limit_names() -> None:
    graph = RowsGraph(WORLD)
    client = _client(graph)
    first = sorted(graph.apps)[0]
    limited = _post(client, "limited-app", {"columns": ["connector"], "limit": 200}).json()
    assert limited["total"] == len(oracle_docs(graph, VIEWER, {"filters": {"apps": [first]}}))
    assert {r["connector"]["id"] for r in limited["rows"]} <= {first}
    other = sorted(graph.apps)[1]
    assert _post(client, "limited-app", {"filters": {"apps": [other]}}).json()["total"] == 0, "the request cannot widen the limit"
    folder = _post(client, "limited-folder", {})
    assert folder.status_code == 403 and folder.json()["error"] == "connection_limited"


def test_every_enumerated_id_goes_through_check_access_with_the_request_access(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = RowsGraph(WORLD)
    seen: list[dict[str, Any]] = []
    real = IGraphDBProvider.check_access

    async def recording(self: RowsGraph, user_key: str, org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        seen.append({"user_key": user_key, "org_id": org_id, **kw})
        return await real(self, user_key, org_id, **kw)

    monkeypatch.setattr(RowsGraph, "check_access", recording)
    response = _post(_client(graph), "session", {})
    assert response.status_code == 200
    walk = [kw for name, kw in graph.calls if name == "record_filter_readable"]
    assert len(walk) == 1 and walk[0]["connector_ids"] == sorted(graph.apps), "an unscoped request reads every app of the org"
    listed = graph.ns.id(VIEWER)
    listed_ids = set(_copies(graph))
    asked_nodes = {n for call in seen for n in call.get("node_ids", ())}
    assert asked_nodes == listed_ids, "every copy of every reached document is checked; none skipped"
    access = next(kw for name, kw in graph.calls if name == "get_knowledge_hub_access_v3")
    assert access["user_key"] == listed
    for call in seen:
        assert call["access"] == {"standin_access_for": listed}, "the request's access goes to every check"
        assert "scopes" not in call, "no row scopes: filters run in Python"
        assert 0 < call["timeout"] <= route.DEADLINE_SECONDS, "the remaining budget is the store's timeout"
        assert call["user_key"] == listed and call["org_id"] == graph.ns.org


def _copies(graph: RowsGraph) -> list[str]:
    import asyncio

    async def read() -> list[str]:
        org = graph.ns.org
        vrids, _ = await graph.record_filter_readable(graph.ns.id(VIEWER), org, connector_ids=sorted(graph.apps), filters=None,
                                                      time_range=None, ceiling=10**9)
        rows = await graph.get_vrid_copies(org, vrids, metadata_filters=None, time_range=None, after=None, limit=10**9)
        return [rid for rid, *_ in rows]

    return asyncio.run(read())


LINK_CASES = [
    ("Drive", "DRIVE", {}, "source"),
    ("OneDrive", "ONEDRIVE", {}, "page"),  # its links spell the folders above the file
    ("SharePoint Online", "SHAREPOINT ONLINE", {}, "page"),
    ("SharePoint Online", "KB", {}, "page"),  # a write put the knowledge base's name over the source's
    ("Drive", None, {}, "page"),
    ("Drive", "DRIVE", {"hideWeburl": True}, None),
]


@pytest.mark.parametrize(("app_type", "name", "props", "want"), LINK_CASES)
def test_a_rows_link_follows_the_link_rule(app_type: str, name: str | None, props: dict[str, Any], want: str | None) -> None:
    """A source link can spell folders the reader may not read, so a row gives it only for a source that keeps links."""
    graph = RowsGraph(WORLD)
    for app in graph.apps.values():
        app["type"] = app_type
    for record in graph.records.values():
        record.update(connectorName=name, **props)
    rows = _post(_client(graph), "session", {"columns": ["webUrl"], "limit": 200}).json()["rows"]
    assert rows
    for row in rows:
        rid = row["recordId"]
        assert row["webUrl"] == {"source": graph.records[rid]["webUrl"], "page": f"/record/{rid}", None: None}[want]


def test_a_row_whose_app_the_store_does_not_answer_gives_the_records_page() -> None:
    graph = RowsGraph(WORLD, faults=["get_document"])
    for app in graph.apps.values():
        app["type"] = "Drive"
    for record in graph.records.values():
        record["connectorName"] = "DRIVE"
    rows = _post(_client(graph), "session", {"columns": ["webUrl"], "limit": 200}).json()["rows"]
    assert rows and all(row["webUrl"] == f"/record/{row['recordId']}" for row in rows)


FAULTS = ["get_user_by_user_id", "get_knowledge_hub_access_v3", "record_filter_readable", "get_vrid_copies", "check_access_rows",
          "get_records_by_record_ids", "get_org_apps"]


@pytest.fixture
def small_deadline(monkeypatch: pytest.MonkeyPatch) -> float:
    monkeypatch.setattr(route, "DEADLINE_SECONDS", 0.8)
    monkeypatch.setattr(route, "_MARGIN", 0.2)
    return 0.8


class RouteClock:
    """When the route started a request and when it asked to be woken to answer. The fixed deadline is the route's own
    arithmetic, so it is checked exactly there; the wall clock is only checked for "never early", because a busy host can
    wake a test late but never early."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self.wakes: list[float] = []

    def monotonic(self) -> float:
        now = time.monotonic()
        self.calls.append(now)
        return now

    def offset(self) -> float:
        """Seconds from the route's start to the answer it scheduled."""
        return (self.wakes[-1] if self.wakes else self.calls[-1]) - self.calls[0]


def install_clock(monkeypatch: pytest.MonkeyPatch) -> RouteClock:
    clock = RouteClock()
    current = route.asyncio

    async def sleep(seconds: float) -> None:
        clock.wakes.append(time.monotonic() + seconds)
        await current.sleep(seconds)

    monkeypatch.setattr(route, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(route, "asyncio", SimpleNamespace(wait_for=current.wait_for, sleep=sleep))
    return clock


def answer_once(monkeypatch: pytest.MonkeyPatch, graph: RowsGraph, body: dict[str, Any]) -> tuple[Response, float, float]:
    """The response, its wall-clock time and the offset the route scheduled it at."""
    clock = install_clock(monkeypatch)
    started = time.monotonic()
    response = _post(_client(graph), "session", body)
    return response, time.monotonic() - started, clock.offset()


def assert_at_the_deadline(deadline: float, elapsed: float, offset: float, what: str) -> None:
    assert abs(offset - deadline) < 0.005, f"{what}: the route scheduled its answer at {offset:.3f}s, not at {deadline}s"
    assert elapsed >= deadline - 0.02, f"{what}: answered at {elapsed:.3f}s, before the deadline"
    assert elapsed < deadline + 5, f"{what}: answered at {elapsed:.3f}s"


@pytest.mark.parametrize("fault", FAULTS)
def test_any_access_read_failure_is_one_503_and_never_a_partial_answer(
    fault: str, small_deadline: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = RowsGraph(WORLD, faults={fault})
    response, elapsed, offset = answer_once(monkeypatch, graph, {"columns": ["connector"], "filters": {"apps": sorted(graph.apps)}})
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable", "detail": route.UNAVAILABLE_DETAIL}
    assert_at_the_deadline(small_deadline, elapsed, offset, fault)


def test_work_past_the_deadline_is_the_same_503_at_the_same_time(small_deadline: float, monkeypatch: pytest.MonkeyPatch) -> None:
    a, ta, oa = answer_once(monkeypatch, RowsGraph(WORLD, faults={"get_user_by_user_id"}), {})
    b, tb, ob = answer_once(monkeypatch, RowsGraph(WORLD, delay=0.3), {})
    assert a.status_code == b.status_code == 503 and a.json() == b.json()
    assert_at_the_deadline(small_deadline, ta, oa, "a failure at once")
    assert_at_the_deadline(small_deadline, tb, ob, "work past the deadline")


def test_a_crowd_under_a_granted_container_changes_neither_kind_nor_time_of_a_failure(
    small_deadline: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = RowsGraph(WORLD, delay=0.15)
    twin = RowsGraph(with_crowd(WORLD, VIEWER, 2_000), delay=0.15)
    assert len(twin.records) > len(base.records)
    results = [answer_once(monkeypatch, g, {"groupBy": ["connector"]}) for g in (base, twin)]
    assert {r.status_code for r, _, _ in results} == {503}
    assert len({r.content for r, _, _ in results}) == 1
    for (_, elapsed, offset), what in zip(results, ("base", "crowd"), strict=True):
        assert_at_the_deadline(small_deadline, elapsed, offset, what)


def test_every_store_read_ends_on_the_store_at_the_deadline() -> None:
    """Each read of a rows answer carries the time left before the route's deadline as its server-side limit, so a
    read the route stopped waiting for does not run on: the demo-app, user, app, reach, copies, check and projection reads
    alike."""
    graph = RowsGraph(WORLD)
    response = _post(_client(graph), "session", {"groupBy": ["connector"]})
    assert response.status_code == 200
    names = {name for name, _ in graph.calls}
    assert {"record_filter_readable", "get_vrid_copies", "check_access_rows", "get_records_by_record_ids", "get_org_apps",
            "get_user_by_user_id"} <= names, names
    limits = [kw["store_limit"] for _, kw in graph.calls]
    assert all(limit is not None and 0 < limit <= route.DEADLINE_SECONDS for limit in limits), graph.calls


def test_an_unknown_user_reads_nothing_and_no_store_is_asked_for_their_records() -> None:
    graph = RowsGraph(WORLD)
    users = _users(graph)
    users["session"]["userId"] = "w-nobody"
    response = _post(_client(graph, users), "session", {})
    assert response.status_code == 200 and response.json()["total"] == 0 and response.json()["rows"] == []
    assert not any(name in ("record_filter_readable", "get_vrid_copies") for name, _ in graph.calls)


def test_while_a_restart_warm_up_runs_every_viewer_gets_warming_up_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a store restart the rows reads are cold until the warm-up has run: meanwhile every rows call answers a typed
    ``warming_up`` at once, before any read, the same body for every viewer and whatever the world holds."""
    warmup = warm.RowsWarmup(RowsGraph(WORLD), None, logging.getLogger("t"))
    warmup.holding_since = time.monotonic()
    monkeypatch.setattr(warm.RowsWarmup, "current", warmup)
    answers = []
    for world in (WORLD, with_crowd(WORLD, VIEWER, 500)):
        graph = RowsGraph(world)
        client = _client(graph)
        for user in ("session", "pat-kb"):
            clock = install_clock(monkeypatch)
            response = _post(client, user, {"groupBy": ["connector"]})
            answers.append((response.status_code, response.content, response.headers.get("retry-after")))
            assert clock.wakes == [], "answered at once: the route never waited for its deadline"
        assert graph.calls == [], "no read before the answer"
    assert len(set(answers)) == 1
    status, content, retry = answers[0]
    assert status == 503 and retry == str(route.WARMING_UP_RETRY_SECONDS)
    assert json.loads(content) == {"error": "warming_up", "detail": route.WARMING_UP_DETAIL,
                                   "retryAfterSeconds": route.WARMING_UP_RETRY_SECONDS}


def test_without_a_restart_warm_up_the_route_answers_as_usual(monkeypatch: pytest.MonkeyPatch) -> None:
    warmup = warm.RowsWarmup(RowsGraph(WORLD), None, logging.getLogger("t"))
    warmup.running = True  # the start-up warm-up holds nothing
    monkeypatch.setattr(warm.RowsWarmup, "current", warmup)
    assert _post(_client(RowsGraph(WORLD)), "session", {}).status_code == 200


def test_a_failed_answer_asks_the_warm_up_to_read_the_server_start_time_at_once(
    small_deadline: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store that restarted shows only in its start time: a failed answer wakes the warm-up's check at once, so the
    hold starts within this answer rather than at the next tick."""
    warmup = warm.RowsWarmup(RowsGraph(WORLD), None, logging.getLogger("t"))
    monkeypatch.setattr(warm.RowsWarmup, "current", warmup)
    response = _post(_client(RowsGraph(WORLD, faults={"get_user_by_user_id"})), "session", {})
    assert response.status_code == 503 and response.json()["error"] == "unavailable"
    assert warmup.wake.is_set()


def test_too_broad_names_only_a_narrowing_that_brings_it_under_the_bound() -> None:
    """The bound counts readable documents before the type and date filters run, so only fewer connectors or
    collections can bring a request under it."""
    graph = RowsGraph(WORLD)
    graph.record_rows_max = 0
    response = _post(_client(graph), "session", {"filters": {"mimeTypes": ["text/plain"]}})
    assert response.status_code == 422 and response.json()["error"] == "too_many"
    detail = response.json()["detail"].lower()
    assert "connector" in detail and "collection" in detail
    assert "type" not in detail and "date" not in detail


def test_the_listing_is_read_live_never_from_a_cached_map() -> None:
    """A cached map can miss a document the caller can open now; the never-cached copies listing cannot."""

    class CachedMapRefused(RowsGraph):
        async def get_accessible_virtual_record_ids(self, *_: object, **__: object) -> dict[str, str]:
            raise AssertionError("the rows read a listing a cache may answer")

    graph = CachedMapRefused(WORLD)
    response = _post(_client(graph), "session", {})
    assert response.status_code == 200
    assert response.json()["total"] == len(oracle_docs(graph, VIEWER, {}))


def test_the_projection_read_takes_the_remaining_budget_as_its_timeout() -> None:
    graph = RowsGraph(WORLD)
    assert _post(_client(graph), "session", {}).status_code == 200
    reads = [kw for name, kw in graph.calls if name == "get_records_by_record_ids"]
    assert reads
    for kw in reads:
        assert kw.get("timeout") is not None and 0 < kw["timeout"] <= route.DEADLINE_SECONDS
