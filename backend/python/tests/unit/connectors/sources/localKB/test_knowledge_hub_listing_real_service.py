"""The listing refill through the router against the real KnowledgeHubService: real signing, the real 900 s age
check and real extension matching, with only the graph provider faked as a keyset source. A mocked clock moves time.

- A bounded cursor whose unsigned `t` is rewritten to now, around a service cursor signed more than 900 s ago: 400.
- A walk of hops each under 900 s apart, over 900 s in total: every admitted row once, none lost, none repeated.
- A service cursor lifted out of a bounded cursor and replayed elsewhere: 400.
- The renewed service cursor keeps user, org, parent, limit, extension and boundary; another user or org gets 400.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import edition_services
from app.connectors.sources.localKB.api import knowledge_hub_router as R
from app.connectors.sources.localKB.handlers.kh_listing_ext import (
    EXT_CURSOR_MAX_AGE,
    NO_LISTING,
    KnowledgeHubListing,
    listing_unavailable,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.utils.kh_cursor import decode, derive_cursor_secret

SECRET = derive_cursor_secret("test-secret")
PARENT = "33333333-3333-4333-8333-333333333333"
OTHER = "44444444-4444-4444-8444-444444444444"
N = 3000
ROWS = [{"id": f"r{i:05d}", "name": f"n{i:05d}", "nodeType": "record", "sortKey": f"n{i:05d}", "nullRank": 0,
         "origin": "COLLECTION", "createdAt": 1, "updatedAt": 2, "hasChildren": False} for i in range(N)]
ADMITTED = {r["id"] for i, r in enumerate(ROWS) if i % 50 == 0}
ARGS: dict[str, Any] = {"only_containers": False, "page": 1, "limit": 5, "sort_by": "name", "sort_order": "asc", "q": None,
                        "node_types": None, "record_types": None, "origins": None, "connector_ids": None, "indexing_status": None,
                        "created_at": None, "updated_at": None, "size": None, "flattened": None, "include": None}


class Clock:
    def __init__(self) -> None:
        self.now = 1_900_000_000.0

    def __call__(self) -> float:
        return self.now


class Listing(KnowledgeHubListing):
    active = True

    def canonical(self, params: Any) -> str | None:  # noqa: ANN401
        return params.get("k")

    async def prepare(self, ext: str) -> object:
        return {}

    def boundary(self):  # noqa: ANN201
        return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def scope(self, prepared: object):  # noqa: ANN201
        yield

    def deadline_seconds(self) -> float:
        return 50.0

    async def admits(self, items: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(i.id for i in items if i.id in ADMITTED)

    def unavailable(self) -> HTTPException:
        return listing_unavailable()


async def hook_on(params, user_id, org_id, gp, cs, *, cursor_ext=None):  # noqa: ANN201
    return Listing() if (params.get("k") or cursor_ext is not None) else NO_LISTING


async def hook_off(*a, **k):  # noqa: ANN201
    return NO_LISTING


def page_v3(**kw: Any) -> dict:  # noqa: ANN401
    after = kw.get("after")
    start = 0
    if after:
        start = next((i for i, r in enumerate(ROWS) if (r["sortKey"], r["id"]) > (after["sortKey"], after["id"])), N)
    rows = ROWS[start:start + kw["limit"]]
    scope = {"admitted": True, "nodeId": kw.get("start_id"), "currentNode": {"id": kw.get("start_id"), "name": "C",
             "nodeType": "recordGroup"}, "parentNode": None, "breadcrumbs": []}
    return {"rows": rows, "hasMore": start + len(rows) < N, "total": N, "counts": None, "scope": scope}


@pytest.fixture
def service() -> KnowledgeHubService:
    log = logging.getLogger("kh_listing_real_service")
    log.setLevel(logging.CRITICAL)
    graph = AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "uk1"}
    graph.get_knowledge_hub_access_context_v2.return_value = {"grantee_ids": ["uk1"], "gated_app_ids": ["app1"]}
    graph.get_hidden_app_ids.return_value = []
    graph.get_knowledge_hub_connector_page_v3.side_effect = lambda **kw: page_v3(**kw)
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "test-secret"}
    return KnowledgeHubService(logger=log, graph_provider=graph, config_service=config)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr("time.time", c)
    monkeypatch.setattr(R, "ids_outside_connection", AsyncMock(return_value=set()))
    monkeypatch.setattr(R, "refuse_outside_connection", AsyncMock())
    return c


def req(qp: dict, user: str = "u1", org: str = "o1") -> MagicMock:
    r = MagicMock()
    r.state.user = {"userId": user, "orgId": org, "role": "member"}
    r.app.state.graph_provider = MagicMock()
    r.query_params = qp
    return r


async def ask(service: KnowledgeHubService, qp: dict, cursor: str | None, *, hook: Any = hook_on,  # noqa: ANN401
              parent: str | None = PARENT, user: str = "u1") -> Any:  # noqa: ANN401
    with patch.object(edition_services, "knowledge_hub_listing", hook):
        return await R._handle_get_nodes(request=req(qp, user), knowledge_hub_service=service, cursor=cursor,
                                         parent_id=parent, parent_type="recordGroup" if parent else None, **ARGS)


def body(token: str) -> dict:
    raw = token[5:]
    return json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))


def tok(payload: dict) -> str:
    return "lim1." + base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")


async def status(coro: Any) -> int:  # noqa: ANN401
    try:
        await coro
    except HTTPException as exc:
        return exc.status_code
    return 200


class TestRealServiceAge:
    async def test_a_fresh_t_around_an_inner_cursor_signed_over_900_s_ago_is_400(self, service, clock) -> None:
        first = await ask(service, {"k": "1"}, None)
        lim1 = first.pagination.nextCursor
        assert lim1 and body(lim1).get("c")
        clock.now += EXT_CURSOR_MAX_AGE + 100
        assert await status(ask(service, {"k": "1"}, lim1)) == 400                     # its own t
        forged = tok({**body(lim1), "t": int(clock.now)})                              # t rewritten, inner c old
        assert await status(ask(service, {"k": "1"}, forged)) == 400

    async def test_a_hop_just_inside_the_limit_resumes(self, service, clock) -> None:
        first = await ask(service, {"k": "1"}, None)
        clock.now += EXT_CURSOR_MAX_AGE - 5
        assert await status(ask(service, {"k": "1"}, first.pagination.nextCursor)) == 200

    @pytest.mark.parametrize("gap", [300, 600, 890])
    async def test_a_walk_over_900_s_in_total_loses_and_repeats_nothing(self, service, clock, gap: int) -> None:
        seen: list[str] = []
        cursor, hops = None, 0
        while True:
            page = await ask(service, {"k": "1"}, cursor)
            seen += [i.id for i in page.items]
            cursor = page.pagination.nextCursor
            if not cursor:
                break
            hops += 1
            clock.now += gap
        assert hops * gap > EXT_CURSOR_MAX_AGE
        assert len(seen) == len(set(seen)) and set(seen) == ADMITTED

    @pytest.mark.parametrize("gap", [400, 890])
    async def test_a_dense_walk_resuming_inside_one_batch_outlives_the_limit(self, service, clock, gap: int,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
        dense = {r["id"] for i, r in enumerate(ROWS) if i % 2 == 0 or i < 30}   # many pages resume inside one 200-row batch
        monkeypatch.setitem(globals(), "ADMITTED", dense)
        seen: list[str] = []
        cursor, hops = None, 0
        while hops < 60:
            page = await ask(service, {"k": "1"}, cursor)
            seen += [i.id for i in page.items]
            cursor = page.pagination.nextCursor
            if not cursor:
                break
            hops += 1
            clock.now += gap
        assert hops * gap > EXT_CURSOR_MAX_AGE
        assert len(seen) == len(set(seen))
        ordered = sorted(dense)
        assert seen == ordered[:len(seen)]          # in order, nothing skipped

    async def test_the_renewed_inner_cursor_keeps_everything_but_its_stamp(self, service, clock) -> None:
        first = await ask(service, {"k": "1"}, None)
        clock.now += 600
        second = await ask(service, {"k": "1"}, first.pagination.nextCursor)
        a = decode(body(first.pagination.nextCursor)["c"], SECRET)
        b = decode(body(second.pagination.nextCursor)["c"], SECRET)
        assert b.issued_at_ms > a.issued_at_ms
        assert (b.user_id, b.org_id, b.parent_id, b.limit_apps, b.filters.get("ext"), b.mode) == \
               (a.user_id, a.org_id, a.parent_id, a.limit_apps, a.filters.get("ext"), a.mode)

    async def test_renewal_refuses_another_user(self, service, clock) -> None:
        first = await ask(service, {"k": "1"}, None)
        assert await status(ask(service, {"k": "1"}, first.pagination.nextCursor, user="u2")) == 400

    @pytest.mark.parametrize("how", ["no-param", "hook-off", "hook-off-param", "other-parent", "root"])
    async def test_a_lifted_inner_cursor_is_400(self, service, clock, how: str) -> None:
        first = await ask(service, {"k": "1"}, None)
        inner = body(first.pagination.nextCursor)["c"]
        qp = {"k": "1"} if how.endswith("param") else {}
        hook = hook_off if how.startswith("hook-off") else hook_on
        parent = OTHER if how == "other-parent" else None if how == "root" else PARENT
        r = await status(ask(service, qp, inner, hook=hook, parent=parent))
        assert r == 400


def test_renewed_cursor_is_on_no_route() -> None:
    import inspect

    for route in R.knowledge_hub_router.routes:
        src = inspect.getsource(route.endpoint)
        assert "renewed_cursor" not in src
    assert dataclasses  # keep import
