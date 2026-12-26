"""``totalItems`` that stops at a provider's cap says so (``totalCapped``), on every page of the listing, and an exact total stays as it was."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI

from app.connectors.sources.localKB.api import knowledge_hub_router as router_module
from app.connectors.sources.localKB.api.knowledge_hub_models import (
    CountsInfo,
    KnowledgeHubNodesResponse,
    PaginationInfo,
)
from app.connectors.sources.localKB.api.knowledge_hub_router import (
    get_knowledge_hub_service,
    knowledge_hub_router,
)
from app.connectors.sources.localKB.handlers import kh_search
from app.connectors.sources.localKB.handlers.kh_search import SearchPage, search_page
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.utils.kh_cursor import Boundary, KnowledgeHubCursor, decode, encode
from tests.support.openapi_spec import openapi_spec

from .test_kh_search import ORG, SECRET, USER_ID, USER_KEY, FakeProvider, row


class CappedProvider(FakeProvider):
    """The provider's own cap: it counts to ``cap`` and says it stopped, unless it is asked for the exact total."""

    def __init__(self, *a, cap: int, **k) -> None:
        super().__init__(*a, **k)
        self.cap = cap

    async def get_knowledge_hub_connector_page_v3(self, *, app_id, **kwargs) -> dict:
        out = await super().get_knowledge_hub_connector_page_v3(app_id=app_id, **kwargs)
        if out["total"] is not None and out["total"] > self.cap and not kwargs.get("exact_total"):
            out["total"], out["totalCapped"] = self.cap, True
        return out


def _rows(n: int) -> list[dict]:
    return [row(f"r{i:03d}", f"name{i:03d}") for i in range(n)]


def test_a_cursor_carries_the_flag_only_when_it_is_set_and_old_cursors_read_as_exact() -> None:
    boundary = Boundary.of(row("a", "a"))
    capped = encode(KnowledgeHubCursor(boundary=boundary, total=10_000, total_capped=True), SECRET)
    exact = encode(KnowledgeHubCursor(boundary=boundary, total=7), SECRET)
    assert decode(capped, SECRET).total_capped is True and decode(exact, SECRET).total_capped is False
    assert "tk" in KnowledgeHubCursor(boundary=boundary, total=1, total_capped=True).to_wire()
    assert "tk" not in KnowledgeHubCursor(boundary=boundary, total=1).to_wire()          # cursors of an exact total are the bytes they were


def test_a_capped_total_is_flagged_on_the_first_page_and_carried_to_the_next() -> None:
    provider = CappedProvider({"c1": _rows(12)}, cap=5)
    first = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=2))
    assert first.total == 5 and first.total_capped is True and first.next_cursor
    second = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=2, cursor_token=first.next_cursor))
    assert second.total == 5 and second.total_capped is True                           # the total was counted once; so was the cap


def test_an_exact_total_asked_for_replaces_the_carried_lower_bound_and_is_carried_on() -> None:
    provider = CappedProvider({"c1": _rows(12), "c2": [row("z", "z")]}, cap=5)

    def page(**kw) -> SearchPage:
        provider.calls.clear()
        return asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=2, **kw))
    first = page()
    assert (first.total, first.total_capped) == (6, True) and not any("exact_total" in c for c in provider.calls)      # a backend that counts no further is not asked
    second = page(cursor_token=first.next_cursor, exact_total=True)
    assert (second.total, second.total_capped, second.start_index) == (13, False, 3)
    third = page(cursor_token=second.next_cursor, exact_total=True)
    assert (third.total, third.total_capped, third.start_index) == (13, False, 5) and not any("exact_total" in c for c in provider.calls)      # nothing is counted again


@pytest.mark.asyncio
async def test_exact_totals_have_turns_of_their_own(monkeypatch) -> None:
    """Counting every row can take seconds: EXACT_MAX_CONCURRENCY connectors at once for the whole process, and a page waits for none of them."""
    class Counting(FakeProvider):
        counting = most = 0
        go = asyncio.Event()

        async def get_knowledge_hub_connector_page_v3(self, *, app_id, **kwargs) -> dict:
            if kwargs.get("exact_total"):
                self.counting += 1
                self.most = max(self.most, self.counting)
                await self.go.wait()
                self.counting -= 1
            return await super().get_knowledge_hub_connector_page_v3(app_id=app_id, **kwargs)
    monkeypatch.setattr(kh_search, "SHARED_MAX_CONCURRENCY", 1)
    provider = Counting({f"c{i}": _rows(3) for i in range(5)})

    def search(**kw) -> asyncio.Task[SearchPage]:
        return asyncio.create_task(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=2, **kw))
    counts = [search(exact_total=True) for _ in range(2)]
    assert (await asyncio.wait_for(search(), 10)).total == 15
    provider.go.set()
    assert [(await c).total for c in counts] == [15, 15] and provider.most == kh_search.EXACT_MAX_CONCURRENCY


@pytest.mark.asyncio
@pytest.mark.parametrize(("leaves", "limited"), [(True, False), (True, True), (False, False)])      # limited: a connected app that may see one source only
async def test_an_exact_total_nobody_waits_for_any_more_is_ended(monkeypatch, leaves, limited) -> None:
    """It would hold its turn to the end. Both services sign callers in with a ``BaseHTTPMiddleware``, behind which a request never says that its client left."""
    counting, ended = asyncio.Event(), asyncio.Event()

    class Counting:
        async def get_nodes(self, **query) -> KnowledgeHubNodesResponse:
            assert query["include"] == ["exactTotal"] and ("within_app_ids" in query) is limited
            counting.set()
            try:
                await (asyncio.Event().wait() if leaves else asyncio.sleep(0.1))
            except asyncio.CancelledError:
                ended.set()
                raise
            return KnowledgeHubNodesResponse(success=True, items=[], pagination=PaginationInfo(limit=1, totalItems=7, hasNext=False, hasPrev=False))
    if limited:
        monkeypatch.setattr(router_module, "connection_limit", lambda _user: {"apps": ["app1"]})
        monkeypatch.setattr(router_module, "connection_apps", AsyncMock(return_value=(["app1"], set())))
    app = FastAPI()

    @app.middleware("http")
    async def sign_in(request, call_next) -> object:
        request.state.user = {"userId": "u1", "orgId": "o1"}
        return await call_next(request)
    app.state.graph_provider = MagicMock()
    app.include_router(knowledge_hub_router)
    app.dependency_overrides[get_knowledge_hub_service] = Counting
    sent, came = [], [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> dict:
        if came:
            return came.pop()
        await (counting if leaves else asyncio.Event()).wait()
        return {"type": "http.disconnect"}

    async def send(message) -> None:
        sent.append(message)
    path = "/api/v1/knowledge-hub/nodes"
    scope = {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"include=exactTotal&limit=1", "headers": [], "scheme": "http",
             "server": ("test", 80), "client": ("test", 1), "http_version": "1.1", "root_path": ""}
    await asyncio.wait_for(app(scope, receive, send), 10)
    assert (sent[0]["status"], ended.is_set()) == ((499, True) if leaves else (200, False))


def test_an_exact_total_is_not_flagged() -> None:
    page = asyncio.run(search_page(FakeProvider({"c1": _rows(3)}), user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=10))
    assert page.total == 3 and page.total_capped is False


@pytest.fixture
def service() -> KnowledgeHubService:
    import logging
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "test-secret"}
    graph = AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "uk1"}
    graph.get_knowledge_hub_access_context_v2.return_value = {"grantee_ids": ["uk1"], "gated_app_ids": ["app1"]}
    graph.get_hidden_app_ids.return_value = []
    return KnowledgeHubService(logger=logging.getLogger("t"), graph_provider=graph, config_service=config)


def _envelope(total: int, capped: bool | None) -> dict:
    part = {"partitionId": "p1", "partitionKind": "BROWSE", "appId": None, "rows": [{"id": "app1", "name": "A", "nodeType": "app", "sortKey": "a", "nullRank": 0,
                                                                                       "origin": "CONNECTOR", "createdAt": 1, "updatedAt": 2, "hasChildren": False}],
            "hasMore": True, "exhausted": False, "total": total, "ids": [], "countsByType": {"app": total}}
    if capped is not None:
        part["totalCapped"] = capped
    return {"partitions": [part], "scope": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(("capped", "want"), [(True, True), (False, False), (None, False)])
async def test_the_response_says_whether_the_total_is_a_lower_bound(service, capped, want) -> None:
    service.graph_provider.get_knowledge_hub_root_nodes_v2.return_value = _envelope(10_000, capped)
    out = await service.get_nodes(user_id="u1", org_id="o1", limit=200, include=["counts"])
    p = out.pagination
    assert p.totalItems == 10_000 and p.totalCapped is want
    assert p.totalPages == 50                                                             # still an integer, still ceil(totalItems / limit)
    assert out.counts.total == 10_000 and out.counts.capped is want


def test_the_models_default_to_exact_and_the_spec_documents_the_new_fields() -> None:
    plain = PaginationInfo(limit=1, totalItems=0, hasNext=False, hasPrev=False)
    assert plain.totalCapped is False and plain.exactTotalAvailable is False
    assert CountsInfo(items=[], total=0).capped is False
    schemas = openapi_spec()["components"]["schemas"]
    pagination = schemas["KnowledgeHubNodesResponse"]["properties"]["pagination"]
    for name in ("totalCapped", "exactTotalAvailable"):
        assert pagination["properties"][name]["type"] == "boolean" and name not in pagination["required"]
    counts = schemas["KnowledgeHubNodesResponse"]["properties"]["counts"]["properties"]
    assert counts["capped"]["type"] == "boolean" and set(counts) >= {"items", "total", "capped"}


@pytest.mark.asyncio
async def test_a_connector_page_that_stops_early_with_no_rows_goes_on_and_keeps_its_capped_total(service) -> None:
    """The browse of one connector carries the provider's resume position and its capped total, as a page over several does."""
    row1 = {"id": "r1", "name": "One", "nodeType": "record", "sortKey": "one", "nullRank": 0, "origin": "CONNECTOR", "createdAt": 1, "updatedAt": 2, "hasChildren": False}
    stopped = {"rows": [], "hasMore": True, "total": 10_000, "totalCapped": True, "counts": None, "scope": None,
               "resume": {"nullRank": 0, "sortKey": "a", "id": "r0"}}
    rest = {"rows": [row1], "hasMore": False, "total": None, "counts": None, "scope": None}
    service.graph_provider.get_knowledge_hub_connector_page_v3.side_effect = [stopped, rest]
    out = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app", flattened=True, limit=20)
    assert [i.id for i in out.items] == ["r1"]                                            # the empty page went on from where the scan stopped
    assert out.pagination.totalItems == 10_000 and out.pagination.totalCapped is True     # and its total stayed a lower bound


def test_a_capped_total_below_the_rows_shown_is_raised_to_them_on_every_page() -> None:
    """A capped count admits what the access check says of its first candidates, which can be fewer than a page that read on: "3+" over 9 rows."""
    provider = CappedProvider({"c1": _rows(12)}, cap=2)
    first = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4))
    assert len(first.rows) == 4 and first.total == 4 and first.total_capped is True
    second = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4, cursor_token=first.next_cursor))
    assert second.end_index == 8 and second.total == 8 and second.total_capped is True       # the rows shown so far, not the carried count
    back = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4, cursor_token=second.prev_cursor))
    assert back.end_index == 4 and back.total == 8                                           # going back keeps what was shown


def _connector_page(n: int, total: int, capped: bool, start: int = 0) -> dict:
    rows = [{"id": f"r{i}", "name": f"R{i}", "nodeType": "record", "sortKey": f"r{i:03d}", "nullRank": 0, "origin": "CONNECTOR", "createdAt": 1, "updatedAt": 2,
             "hasChildren": False} for i in range(start, start + n)]
    return {"rows": rows, "hasMore": True, "total": total, "totalCapped": capped, "counts": None, "scope": None}


@pytest.mark.asyncio
async def test_a_connector_listing_never_reports_fewer_than_its_page(service) -> None:
    service.graph_provider.get_knowledge_hub_connector_page_v3.return_value = _connector_page(9, 3, True)
    out = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app", flattened=True, limit=9, q="x")
    assert len(out.items) == 9 and out.pagination.totalItems >= len(out.items) and out.pagination.totalCapped is True
    service.graph_provider.get_knowledge_hub_connector_page_v3.return_value = _connector_page(9, 0, False, start=9)
    nxt = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app", flattened=True, limit=9, q="x", cursor=out.pagination.nextCursor)
    assert nxt.pagination.totalItems == 18 and nxt.pagination.totalCapped is True              # page two adds to what page one showed


@pytest.mark.asyncio
@pytest.mark.parametrize("can", [True, False])
async def test_an_exact_total_is_offered_and_asked_for_only_of_a_backend_that_counts_every_row(service, can) -> None:
    graph = service.graph_provider
    graph.kh_exact_totals = AsyncMock(return_value=can)
    graph.get_knowledge_hub_connector_page_v3.side_effect = lambda **kw: _connector_page(2, *((40, False) if kw.get("exact_total") else (10, True)))

    async def ask(**kw) -> tuple[int, bool, bool]:
        page = (await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app", flattened=True, limit=2, q="x", **kw)).pagination
        return page.totalItems, page.totalCapped, page.exactTotalAvailable
    assert await ask() == (10, True, can)
    assert await ask(include=["exactTotal"]) == ((40, False, False) if can else (10, True, False))
    assert ["exact_total" in call.kwargs for call in graph.get_knowledge_hub_connector_page_v3.await_args_list] == [False, can]


@pytest.mark.asyncio
async def test_an_exact_connector_total_is_kept(service) -> None:
    service.graph_provider.get_knowledge_hub_connector_page_v3.return_value = _connector_page(9, 40, False)
    out = await service.get_nodes(user_id="u1", org_id="o1", parent_id="app1", parent_type="app", flattened=True, limit=9, q="x")
    assert out.pagination.totalItems == 40 and out.pagination.totalCapped is False
