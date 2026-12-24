"""The Knowledge Hub listing extension point (``kh_listing_ext``): a no-op by default, driven here by a stub listing.

T-OSS0: with no hook every listing answer, kwarg and deadline is what it was. T-OSS2: the response models accept extra
fields without changing the JSON, or the types ``model_dump`` gives. The cursor tests pin that only ``ext`` travels in a
cursor, that it ages out and that it cannot be swapped for another.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import json
import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import edition_services
from app.connectors.sources.localKB.api import knowledge_hub_router
from app.connectors.sources.localKB.api.knowledge_hub_models import (
    AppliedFilters,
    FiltersInfo,
    KnowledgeHubNodesResponse,
    NodeItem,
    NodeType,
    OriginType,
    PaginationInfo,
)
from app.connectors.sources.localKB.api.knowledge_hub_router import (
    _admits,
    _handle_get_nodes,
)
from app.connectors.sources.localKB.handlers import kh_bounded
from app.connectors.sources.localKB.handlers.kh_bounded import (
    CARRIED_TEXT,
    decode_bounded_cursor,
    encode_bounded_cursor,
)
from app.connectors.sources.localKB.handlers.kh_listing_ext import (
    EXT_CURSOR_MAX_AGE,
    LISTING_UNAVAILABLE_DETAIL,
    NO_LISTING,
    KnowledgeHubListing,
    listing_unavailable,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    BrowseRequestError,
    KnowledgeHubService,
    _reconcile_ext,
)
from app.utils.kh_cursor import decode, derive_cursor_secret, encode
from app.utils.request_deadline import knowledge_hub_deadline_seconds
from tests.edition_overlay import edition_tree_present

SECRET = derive_cursor_secret("test-secret")
DIFFERENT_LISTING = "Invalid cursor: issued for a different listing"

BASE_ARGS: dict[str, Any] = {
    "parent_id": None, "parent_type": None, "only_containers": False, "page": 1, "limit": 50,
    "sort_by": "name", "sort_order": "asc", "q": None, "node_types": None, "record_types": None,
    "origins": None, "connector_ids": None, "indexing_status": None, "created_at": None,
    "updated_at": None, "size": None, "flattened": None, "include": None, "cursor": None,
}


class StubListing(KnowledgeHubListing):
    """A listing hook that records what the request does with it."""

    def __init__(self, *, ext: str | None = "k=1", active: bool = True, deadline: float | None = 50.0) -> None:
        self.active = active
        self.ext = ext
        self.deadline = deadline
        self.events: list[str] = []
        self.deadline_read = 0
        self.prepared_with: list[str] = []
        self.scope_open = False
        self.prepare_raises: BaseException | None = None

    def canonical(self, params: Any) -> str | None:  # noqa: ANN401
        value = params.get("k") if hasattr(params, "get") and not isinstance(params, MagicMock) else None
        if value == "bad":
            raise HTTPException(status_code=400, detail="Invalid filter")
        return value

    async def prepare(self, ext: str) -> object:
        self.events.append("prepare")
        self.prepared_with.append(ext)
        if self.prepare_raises is not None:
            raise self.prepare_raises
        return {"secret": "restriction"}

    @contextlib.contextmanager
    def boundary(self):  # noqa: ANN201
        self.events.append("boundary+")
        try:
            yield
        finally:
            self.events.append("boundary-")

    @contextlib.asynccontextmanager
    async def scope(self, prepared: object):  # noqa: ANN201
        self.events.append("scope+")
        self.scope_open = True
        try:
            yield
        finally:
            self.scope_open = False
            self.events.append("scope-")

    def deadline_seconds(self) -> float | None:
        self.deadline_read += 1
        return self.deadline

    async def admits(self, items: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(item.id for item in items if item.name.startswith("ok"))

    def unavailable(self) -> HTTPException:
        return listing_unavailable()


def _request(query_params: dict[str, str] | None = None) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "user-1", "orgId": "org-1", "role": "member"}
    request.app.state.graph_provider = MagicMock()
    request.query_params = query_params or {}
    return request


def _ok_service(items: list | None = None) -> AsyncMock:
    service = AsyncMock()
    result = KnowledgeHubNodesResponse(
        success=True, items=items or [],
        pagination=PaginationInfo(limit=50, totalItems=len(items or []), hasNext=False, hasPrev=False),
    )
    service.get_nodes.return_value = result
    service.cursor_ext.return_value = None
    return service


def _with_listing(listing: Any) -> Any:  # noqa: ANN401
    return patch.object(edition_services, "knowledge_hub_listing", AsyncMock(return_value=listing))


async def _call(service: AsyncMock, request: MagicMock | None = None, **over: Any) -> Any:  # noqa: ANN401
    return await _handle_get_nodes(request=request or _request(), knowledge_hub_service=service, **{**BASE_ARGS, **over})


@pytest.fixture(autouse=True)
def _no_outside_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(knowledge_hub_router, "ids_outside_connection", AsyncMock(return_value=set()))


# ---------------------------------------------------------------- T-OSS0: no hook, nothing changes

class TestNoListingChangesNothing:
    def test_the_default_listing_is_inert(self) -> None:
        assert edition_services.knowledge_hub_listing.__name__ == "knowledge_hub_listing"
        assert NO_LISTING.active is False
        assert NO_LISTING.canonical({"k": "1"}) is None
        assert NO_LISTING.deadline_seconds() is None
        assert isinstance(NO_LISTING, KnowledgeHubListing)

    @pytest.mark.skipif(edition_tree_present(), reason="an overlay replaces this hook in this checkout")
    async def test_the_edition_factory_returns_it_without_reading_anything(self) -> None:
        config = MagicMock(get_config=AsyncMock(return_value={}))        # nothing saved
        listing = await edition_services.knowledge_hub_listing(MagicMock(), "u", "o", MagicMock(), config, cursor_ext="x")
        assert listing is NO_LISTING

    async def test_the_service_gets_exactly_the_kwargs_it_got_before(self) -> None:
        service = _ok_service()
        await _call(service, author_ids="a1")
        kwargs = service.get_nodes.await_args.kwargs
        assert not {"listing", "ext", "outer_ext"} & set(kwargs)
        service.cursor_ext.assert_not_awaited()

    async def test_the_deadline_is_the_plain_one(self) -> None:
        service = _ok_service()
        seen: list[Any] = []
        real = knowledge_hub_router.deadline_after

        def spy(seconds: Any) -> Any:  # noqa: ANN401
            seen.append(seconds)
            return real(seconds)

        with patch.object(knowledge_hub_router, "deadline_after", spy):
            await _call(service)
        assert seen == [knowledge_hub_deadline_seconds()]

    async def test_a_failure_keeps_its_own_answer(self) -> None:
        service = _ok_service()
        service.get_nodes.side_effect = RuntimeError("boom")
        with pytest.raises(HTTPException) as failed:
            await _call(service)
        assert failed.value.status_code == 500
        assert failed.value.detail != LISTING_UNAVAILABLE_DETAIL

    async def test_a_bounded_cursor_carries_no_listing_key(self) -> None:
        token = encode_bounded_cursor("browse", 3, params={"q": "ab", "listing_ext": None})
        assert "listing_ext" not in decode_bounded_cursor(token).params


# ---------------------------------------------------------------- the seam, driven by a stub

class TestAnActiveListing:
    async def test_prepare_runs_once_and_every_read_runs_in_its_scope(self) -> None:
        service = _ok_service()
        listing = StubListing()
        scopes_seen: list[bool] = []

        async def get_nodes(**kwargs: Any) -> Any:  # noqa: ANN401
            scopes_seen.append(listing.scope_open)
            return service.get_nodes.return_value

        service.get_nodes.side_effect = get_nodes
        with _with_listing(listing):
            await _call(service, request=_request({"k": "1"}))
        assert listing.events == ["boundary+", "prepare", "scope+", "scope-", "boundary-"]
        assert listing.prepared_with == ["1"]
        assert scopes_seen == [True]
        kwargs = service.get_nodes.await_args.kwargs
        assert kwargs["listing"] is listing and kwargs["ext"] == "1" and kwargs["outer_ext"] is None
        assert listing.prepared_with == ["1"]

    async def test_the_prepared_scope_never_reaches_the_service(self) -> None:
        service = _ok_service()
        with _with_listing(StubListing()):
            await _call(service, request=_request({"k": "1"}))
        assert "restriction" not in json.dumps(service.get_nodes.await_args.kwargs, default=str)

    async def test_the_deadline_is_the_listings_while_active(self) -> None:
        service = _ok_service()
        listing = StubListing(deadline=17.0)
        seen: list[Any] = []
        real = knowledge_hub_router.deadline_after
        with patch.object(knowledge_hub_router, "deadline_after", lambda s: (seen.append(s), real(s))[1]), _with_listing(listing):
            await _call(service, request=_request({"k": "1"}))
        assert seen == [17.0]

    async def test_an_inactive_stub_is_not_asked_for_its_deadline(self) -> None:
        service = _ok_service()
        listing = StubListing(ext=None, active=False)
        with _with_listing(listing):
            await _call(service, request=_request())
        assert listing.deadline_read == 0 and listing.events == []
        assert "listing" not in service.get_nodes.await_args.kwargs

    async def test_a_cursor_of_the_service_alone_is_refused_while_a_listing_is_active(self) -> None:
        # An active listing is read only through the refill, which resumes only its own bounded cursor.
        service = _ok_service()
        service.cursor_ext.return_value = "9"
        listing = StubListing()
        with _with_listing(listing) as factory, pytest.raises(HTTPException) as refused:
            await _call(service, request=_request(), cursor="signed.cursor")
        assert refused.value.status_code == 400
        assert factory.await_args_list[-1].kwargs["cursor_ext"] == "9"
        service.get_nodes.assert_not_awaited()

    async def test_the_request_and_its_cursor_naming_two_exts_is_a_400(self) -> None:
        service = _ok_service()
        service.cursor_ext.return_value = "9"
        with _with_listing(StubListing()), pytest.raises(HTTPException) as refused:
            await _call(service, request=_request({"k": "1"}), cursor="signed.cursor")
        assert refused.value.status_code == 400 and refused.value.detail == DIFFERENT_LISTING
        service.get_nodes.assert_not_awaited()

    async def test_a_malformed_value_is_a_400_before_any_read(self) -> None:
        service = _ok_service()
        listing = StubListing()
        with _with_listing(listing), pytest.raises(HTTPException) as refused:
            await _call(service, request=_request({"k": "bad"}))
        assert refused.value.status_code == 400 and "prepare" not in listing.events
        service.get_nodes.assert_not_awaited()

    async def test_a_bounded_cursor_carries_ext_and_returns_it_as_outer_ext(self) -> None:
        token = encode_bounded_cursor("search", 5, params={"q": "ab", "listing_ext": "7"}, bound=kh_bounded.bound_key(None), parent=(None, None))
        assert decode_bounded_cursor(token).params["listing_ext"] == "7"
        service = _ok_service()
        listing = StubListing()
        with _with_listing(listing) as factory:
            await _call(service, request=_request(), cursor=token)
        assert factory.await_args.kwargs["cursor_ext"] == "7"
        assert service.get_nodes.await_args.kwargs["outer_ext"] == "7"
        service.cursor_ext.assert_not_awaited()

    async def test_a_limited_root_is_read_through_the_refill_and_the_cursor_it_issues_carries_the_ext(self) -> None:
        listing = StubListing()
        rows = [NodeItem(id=f"ok{i}", name=f"ok{i}", nodeType=NodeType.RECORD, origin=OriginType.COLLECTION,
                         createdAt=1, updatedAt=1, hasChildren=False) for i in range(3)]
        service = _ok_service(rows)
        service.get_nodes.return_value.pagination = PaginationInfo(limit=50, totalItems=3, hasNext=True, hasPrev=False, nextCursor="c3")
        request = _request({"k": "1"})
        request.state.user = {"userId": "user-1", "orgId": "org-1", "connectionLimit": {"apps": ["a"]}}
        with _with_listing(listing), patch.object(knowledge_hub_router, "connection_limit", lambda user: {"apps": ["a"]}), \
                patch.object(knowledge_hub_router, "connection_apps", AsyncMock(return_value=(frozenset({"a"}), frozenset()))), \
                patch.object(knowledge_hub_router, "_offer_whole_apps_only", lambda *a: None):
            page = await _call(service, request=request, limit=2)
        assert "listing" in service.get_nodes.await_args.kwargs
        assert service.get_nodes.await_args.kwargs["within_app_ids"] == frozenset({"a"})
        assert decode_bounded_cursor(page.pagination.nextCursor).params["listing_ext"] == "1"

    def test_a_row_outside_the_scope_is_not_listed(self) -> None:
        query = {"author_ids": None, "q": None, "node_types": None, "record_types": None, "origins": None,
                 "indexing_status": None, "connector_ids": None, "only_containers": False,
                 "created_at": None, "updated_at": None, "size": None}
        item = NodeItem(id="i", name="n", nodeType=NodeType.RECORD, origin=OriginType.COLLECTION, createdAt=1, updatedAt=1, hasChildren=False)
        assert _admits(item, query) is True
        assert _admits(item, query, admitted=frozenset()) is False
        assert _admits(item, query, admitted=frozenset({"i"})) is True


class TestOneAnswerForEveryFailure:
    """While active every failure but a deliberate 4xx is the same 503, in status, headers and body."""

    def _is_the_constant(self, failure: HTTPException) -> None:
        assert failure.status_code == 503
        assert failure.detail == LISTING_UNAVAILABLE_DETAIL
        assert failure.headers == {"Retry-After": "5"}

    @pytest.mark.parametrize("raised", [
        RuntimeError("driver said: password=hunter2"), TimeoutError("slow"), HTTPException(500, "x"),
        HTTPException(503, "The listing is busy"), ValueError("v"),
    ])
    async def test_prepare_or_read_failures(self, raised: BaseException) -> None:
        for where in ("prepare", "get_nodes"):
            service = _ok_service()
            listing = StubListing()
            if where == "prepare":
                listing.prepare_raises = raised
            else:
                service.get_nodes.side_effect = raised
            with _with_listing(listing), pytest.raises(HTTPException) as failed:
                await _call(service, request=_request({"k": "1"}))
            self._is_the_constant(failed.value)
            assert "hunter2" not in repr(failed.value.detail)

    @pytest.mark.parametrize(("code", "said"), [(500, "db text"), (503, "The listing took too long"), (None, None)])
    async def test_a_failed_result_is_the_same_answer(self, code: int | None, said: str | None) -> None:
        service = _ok_service()
        service.get_nodes.return_value.success = False
        service.get_nodes.return_value.error = said
        service.get_nodes.return_value.errorCode = code
        with _with_listing(StubListing()), pytest.raises(HTTPException) as failed:
            await _call(service, request=_request({"k": "1"}))
        self._is_the_constant(failed.value)

    async def test_the_checks_after_the_read_are_covered_too(self) -> None:
        service = _ok_service()
        refuse = HTTPException(503, "PERMISSION_CHECK_UNAVAILABLE")
        with _with_listing(StubListing()), patch.object(knowledge_hub_router, "ids_outside_connection", AsyncMock(side_effect=refuse)), \
                pytest.raises(HTTPException) as failed:
            await _call(service, request=_request({"k": "1"}))
        self._is_the_constant(failed.value)

    @pytest.mark.parametrize("code", [400, 403, 404, 409, 422])
    async def test_a_deliberate_4xx_passes_through(self, code: int) -> None:
        service = _ok_service()
        service.get_nodes.side_effect = HTTPException(code, "meant")
        with _with_listing(StubListing()), pytest.raises(HTTPException) as failed:
            await _call(service, request=_request({"k": "1"}))
        assert failed.value.status_code == code and failed.value.detail == "meant"

    async def test_a_result_4xx_passes_through(self) -> None:
        service = _ok_service()
        service.get_nodes.return_value.success = False
        service.get_nodes.return_value.error = "Node not found"
        service.get_nodes.return_value.errorCode = 404
        with _with_listing(StubListing()), pytest.raises(HTTPException) as failed:
            await _call(service, request=_request({"k": "1"}))
        assert failed.value.status_code == 404


# ---------------------------------------------------------------- the service: ext in cursors

@pytest.fixture
def service() -> KnowledgeHubService:
    log = logging.getLogger("test_kh_listing_seam")
    log.setLevel(logging.CRITICAL)
    graph = AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "uk1"}
    graph.get_knowledge_hub_access_context_v2.return_value = {"grantee_ids": ["uk1"], "gated_app_ids": ["app1"]}
    graph.get_hidden_app_ids.return_value = []
    scope = {
        "admitted": True, "nodeId": "p1",
        "currentNode": {"id": "p1", "name": "Current", "nodeType": "recordGroup"},
        "parentNode": None, "breadcrumbs": [],
    }
    rows = [{"id": f"r{i}", "name": f"n{i}", "nodeType": "record", "sortKey": f"n{i}", "nullRank": 0, "origin": "COLLECTION",
             "createdAt": 1, "updatedAt": 2, "hasChildren": False} for i in range(2)]
    graph.get_knowledge_hub_connector_page_v3.return_value = {"rows": rows, "hasMore": True, "total": 9, "counts": None, "scope": scope}
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "test-secret"}
    return KnowledgeHubService(logger=log, graph_provider=graph, config_service=config)


async def _page(service: KnowledgeHubService, **over: Any) -> Any:  # noqa: ANN401
    return await service.get_nodes(user_id="u1", org_id="o1", parent_id="p1", parent_type="recordGroup", limit=2, **over)


class TestExtInTheServiceCursor:
    async def test_ext_is_the_only_extra_key_in_a_cursor_and_forces_search(self, service: KnowledgeHubService) -> None:
        result = await _page(service, listing=StubListing(), ext="e1")
        assert result.success
        issued = decode(result.pagination.nextCursor, SECRET, expected_user_id="u1", expected_org_id="o1")
        assert issued.filters["ext"] == "e1"
        assert set(issued.filters) <= {
            "search_query", "node_types", "record_types", "indexing_status", "created_at", "updated_at", "size", "origins",
            "connector_ids", "author_ids", "modifier_ids", "record_group_ids", "only_containers", "ext",
        }
        call = service.graph_provider.get_knowledge_hub_connector_page_v3.await_args.kwargs
        assert call["flatten"] is True

    async def test_no_ext_means_no_key_in_a_cursor(self, service: KnowledgeHubService) -> None:
        result = await _page(service)
        issued = decode(result.pagination.nextCursor, SECRET, expected_user_id="u1", expected_org_id="o1")
        assert "ext" not in issued.filters

    async def test_the_next_page_by_cursor_alone_keeps_its_ext(self, service: KnowledgeHubService) -> None:
        first = await _page(service, listing=StubListing(), ext="e1")
        second = await _page(service, listing=StubListing(), cursor=first.pagination.nextCursor)
        assert second.success
        again = decode(second.pagination.nextCursor, SECRET, expected_user_id="u1", expected_org_id="o1")
        assert again.filters["ext"] == "e1"

    async def test_the_same_ext_again_is_accepted_and_another_is_a_400(self, service: KnowledgeHubService) -> None:
        first = await _page(service, listing=StubListing(), ext="e1")
        same = await _page(service, listing=StubListing(), ext="e1", cursor=first.pagination.nextCursor)
        assert same.success
        other = await _page(service, listing=StubListing(), ext="e2", cursor=first.pagination.nextCursor)
        assert (other.success, other.errorCode, other.error) == (False, 400, DIFFERENT_LISTING)

    async def test_a_cursor_with_ext_and_no_listing_is_a_400_that_echoes_nothing(self, service: KnowledgeHubService) -> None:
        first = await _page(service, listing=StubListing(), ext="secret-ext-value")
        refused = await _page(service, cursor=first.pagination.nextCursor)
        assert (refused.success, refused.errorCode, refused.error) == (False, 400, DIFFERENT_LISTING)
        assert "secret-ext-value" not in refused.model_dump_json()

    async def test_a_plain_cursor_resumed_under_an_ext_is_a_400(self, service: KnowledgeHubService) -> None:
        first = await _page(service)
        refused = await _page(service, listing=StubListing(), ext="e1", cursor=first.pagination.nextCursor)
        assert (refused.errorCode, refused.error) == (400, DIFFERENT_LISTING)

    async def test_an_ext_cursor_older_than_the_limit_is_refused(self, service: KnowledgeHubService) -> None:
        first = await _page(service, listing=StubListing(), ext="e1")
        issued = decode(first.pagination.nextCursor, SECRET)
        old = encode(dataclasses.replace(issued, issued_at_ms=issued.issued_at_ms - (EXT_CURSOR_MAX_AGE + 5) * 1000), SECRET)
        refused = await _page(service, listing=StubListing(), cursor=old)
        assert (refused.success, refused.errorCode) == (False, 400)
        fresh = encode(dataclasses.replace(issued, issued_at_ms=issued.issued_at_ms - (EXT_CURSOR_MAX_AGE - 60) * 1000), SECRET)
        assert (await _page(service, listing=StubListing(), cursor=fresh)).success

    async def test_a_renewed_cursor_is_the_same_cursor_stamped_now(self, service: KnowledgeHubService) -> None:
        first = await _page(service, listing=StubListing(), ext="e1")
        issued = decode(first.pagination.nextCursor, SECRET)
        old = encode(dataclasses.replace(issued, issued_at_ms=issued.issued_at_ms - (EXT_CURSOR_MAX_AGE - 60) * 1000), SECRET)
        renewed = decode(await service.renewed_cursor(old, "u1", "o1"), SECRET, expected_user_id="u1", expected_org_id="o1",
                         max_age_seconds=EXT_CURSOR_MAX_AGE)
        assert renewed.issued_at_ms >= issued.issued_at_ms
        # everything else is the cursor's own: its place, its listing, its owner and its limits
        assert dataclasses.replace(renewed, issued_at_ms=0) == dataclasses.replace(issued, issued_at_ms=0)
        assert renewed.filters["ext"] == "e1" and (renewed.user_id, renewed.org_id) == ("u1", "o1")

    async def test_a_cursor_older_than_the_limit_is_not_renewed(self, service: KnowledgeHubService) -> None:
        first = await _page(service, listing=StubListing(), ext="e1")
        issued = decode(first.pagination.nextCursor, SECRET)
        old = encode(dataclasses.replace(issued, issued_at_ms=issued.issued_at_ms - (EXT_CURSOR_MAX_AGE + 5) * 1000), SECRET)
        with pytest.raises(BrowseRequestError) as refused:
            await service.renewed_cursor(old, "u1", "o1")
        assert refused.value.status_code == 400

    async def test_a_cursor_is_not_renewed_for_another_user_or_org_or_a_forged_one(self, service: KnowledgeHubService) -> None:
        first = await _page(service, listing=StubListing(), ext="e1")
        token = first.pagination.nextCursor
        for who in (("u2", "o1"), ("u1", "o2")):
            with pytest.raises(BrowseRequestError):
                await service.renewed_cursor(token, *who)
        with pytest.raises(BrowseRequestError):
            await service.renewed_cursor(token[:-3] + "AAA", "u1", "o1")

    async def test_a_renewed_cursor_is_still_refused_in_another_listing_or_none(self, service: KnowledgeHubService) -> None:
        first = await _page(service, listing=StubListing(), ext="e1")
        renewed = await service.renewed_cursor(first.pagination.nextCursor, "u1", "o1")
        assert (await _page(service, listing=StubListing(), cursor=renewed)).success
        other = await _page(service, listing=StubListing(), ext="e2", cursor=renewed)
        assert (other.errorCode, other.error) == (400, DIFFERENT_LISTING)
        none = await _page(service, cursor=renewed)
        assert (none.errorCode, none.error) == (400, DIFFERENT_LISTING)

    def test_no_route_takes_an_ext_or_an_age_flag_from_a_request(self) -> None:
        import inspect

        names = {name for route in knowledge_hub_router.knowledge_hub_router.routes for name in inspect.signature(route.endpoint).parameters}
        assert "ext" not in names and "ext_age_by_caller" not in names
        assert "ext_age_by_caller" not in inspect.signature(KnowledgeHubService.get_nodes).parameters

    async def test_a_plain_cursor_never_ages_out_by_this_rule(self, service: KnowledgeHubService) -> None:
        first = await _page(service)
        issued = decode(first.pagination.nextCursor, SECRET)
        old = encode(dataclasses.replace(issued, issued_at_ms=1), SECRET)
        assert (await _page(service, cursor=old)).success

    async def test_a_root_browse_strips_ext_before_the_provider(self, service: KnowledgeHubService) -> None:
        # An active listing forces search, so a root browse is reached only by a cursor an older listing issued.
        service.graph_provider.get_knowledge_hub_root_nodes_v2.return_value = {
            "partitions": [{"rows": [], "hasMore": False, "total": 0, "ids": [], "countsByType": None}], "scope": None}
        original = service._v2_nodes

        async def as_browse(**kw: Any) -> Any:  # noqa: ANN401
            assert kw["ext"] == "e1"                     # the root path really carries an ext here (it joins the filters inside)
            return await original(**{**kw, "flatten": False})

        with patch.object(service, "_v2_nodes", as_browse):
            await service.get_nodes(user_id="u1", org_id="o1", listing=StubListing(), ext="e1")
        # The page itself is not the point (this mock answers search's shape); the root provider has no **kwargs, so an ext reaching it is a TypeError.
        root = service.graph_provider.get_knowledge_hub_root_nodes_v2
        assert root.await_count == 1 and "ext" not in root.await_args.kwargs

    async def test_a_foreign_key_in_an_active_cursor_filter_fails_closed(self, service: KnowledgeHubService) -> None:
        original = service._page_from_partition

        def leaking(*a: Any, **kw: Any) -> Any:  # noqa: ANN401
            kw["filters"] = {**kw["filters"], "restrict": ["x"]}
            return original(*a, **kw)

        with patch.object(service, "_page_from_partition", leaking):
            result = await _page(service, listing=StubListing(), ext="e1")
        assert result.success is False and result.errorCode == 503
        assert result.error == LISTING_UNAVAILABLE_DETAIL

    async def test_every_failure_of_an_active_listing_is_the_constant_result(self, service: KnowledgeHubService) -> None:
        service.graph_provider.get_knowledge_hub_connector_page_v3.side_effect = RuntimeError("neo4j says: bolt://secret-host")
        result = await _page(service, listing=StubListing(), ext="e1")
        assert (result.success, result.errorCode, result.error) == (False, 503, LISTING_UNAVAILABLE_DETAIL)
        assert "secret-host" not in result.model_dump_json()
        plain = await _page(service)
        assert plain.errorCode == 500 and plain.error != LISTING_UNAVAILABLE_DETAIL


class TestReconcile:
    def _cursor(self, ext: str | None) -> Any:  # noqa: ANN401
        return MagicMock(filters={"ext": ext} if ext is not None else {})

    @pytest.mark.parametrize(("url", "outer", "cursor", "active", "expect"), [
        (None, None, None, False, None), (None, None, None, True, None), ("a", None, None, True, "a"),
        (None, "a", None, True, "a"), ("a", "a", "a", True, "a"), (None, None, "a", True, "a"), (None, "a", "a", True, "a"),
    ])
    def test_agreeing_sources(self, url: Any, outer: Any, cursor: Any, active: bool, expect: Any) -> None:  # noqa: ANN401
        got = _reconcile_ext(url_ext=url, outer_ext=outer, cursor=self._cursor(cursor) if cursor else None, active=active)
        assert got == expect

    @pytest.mark.parametrize(("url", "outer", "cursor", "active"), [
        ("a", None, "b", True), (None, "a", "b", True), ("a", "b", None, True), (None, None, "a", False),
        ("a", None, None, False), (None, "a", None, False),
    ])
    def test_disagreement_or_no_listing_is_a_400(self, url: Any, outer: Any, cursor: Any, active: bool) -> None:  # noqa: ANN401
        from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
            BrowseRequestError,
        )

        with pytest.raises(BrowseRequestError) as refused:
            _reconcile_ext(url_ext=url, outer_ext=outer, cursor=self._cursor(cursor) if cursor else None, active=active)
        assert refused.value.status_code == 400 and refused.value.message == DIFFERENT_LISTING

    def test_a_cursor_without_ext_under_an_ext_is_a_400(self) -> None:
        from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
            BrowseRequestError,
        )

        with pytest.raises(BrowseRequestError):
            _reconcile_ext(url_ext="a", outer_ext=None, cursor=self._cursor(None), active=True)


class TestBoundedCursorKey:
    def test_listing_ext_is_a_carried_text_key(self) -> None:
        assert "listing_ext" in CARRIED_TEXT and "author_ids" in CARRIED_TEXT

    def test_a_non_text_listing_ext_is_unreadable(self) -> None:
        import base64

        raw = json.dumps({"m": "browse", "n": 0, "f": {"listing_ext": 5}}).encode()
        token = "lim1." + base64.urlsafe_b64encode(raw).decode().rstrip("=")
        with pytest.raises(ValueError):
            decode_bounded_cursor(token)
        assert kh_bounded.is_bounded_cursor(token)


# ---------------------------------------------------------------- T-OSS2: the models

def _node(**over: Any) -> NodeItem:  # noqa: ANN401
    return NodeItem(id="r1", name="n", nodeType=NodeType.RECORD, origin=OriginType.CONNECTOR, createdAt=1, updatedAt=2, hasChildren=False, **over)


class TestModelsAcceptExtraFields:
    def test_json_with_no_extras_is_what_it_was(self) -> None:
        page = KnowledgeHubNodesResponse(success=True, items=[_node()], filters=FiltersInfo(applied=AppliedFilters()))
        body = json.loads(page.model_dump_json(by_alias=True))
        assert set(body["items"][0]) >= {"id", "nodeType", "origin"} and body["items"][0]["nodeType"] == "record"
        assert "authorIds" not in body["filters"]["applied"]
        assert not [k for k in body if k.startswith("x")]

    def test_model_dump_keeps_the_enum_values_as_text(self) -> None:
        dumped = _node().model_dump()
        assert dumped["nodeType"] == "record" and type(dumped["nodeType"]) is str
        assert type(dumped["origin"]) is str

    def test_the_type_check_catches_extra_allow_without_enum_values(self) -> None:
        """Control: the two-key config keeps the dump's types; ``extra="allow"`` alone turns them into enums."""
        from pydantic import BaseModel, ConfigDict

        class Alone(BaseModel):
            model_config = ConfigDict(extra="allow")
            nodeType: NodeType

        assert Alone(nodeType="record").model_dump()["nodeType"] is NodeType.RECORD
        assert json.loads(Alone(nodeType="record").model_dump_json())["nodeType"] == "record"
        assert _node().model_dump()["nodeType"] == "record"

    def test_extras_ride_through_every_level(self) -> None:
        item = _node(extraField={"k": 1})
        applied = AppliedFilters(extraApplied=["a"])
        page = KnowledgeHubNodesResponse(success=True, items=[item], filters=FiltersInfo(applied=applied), extraPage=7)
        body = json.loads(page.model_dump_json())
        assert body["items"][0]["extraField"] == {"k": 1}
        assert body["filters"]["applied"]["extraApplied"] == ["a"]
        assert body["extraPage"] == 7

    def test_an_unset_extra_is_absent_and_a_none_extra_is_null(self) -> None:
        assert "extraField" not in json.loads(_node().model_dump_json())
        assert json.loads(_node(extraField=None).model_dump_json())["extraField"] is None

    def test_the_schema_differs_only_in_additional_properties(self) -> None:
        for model in (NodeItem, AppliedFilters, KnowledgeHubNodesResponse):
            schema = model.model_json_schema()
            schema.pop("additionalProperties", None)
            assert "extra" not in json.dumps(schema)


# ---------------------------------------------------------------- review fixes

_HOST_IN_ERROR = "config read failed at bolt://" + "secret-host"   # built, so a printed stack line cannot carry it


class _RaisingListing(StubListing):
    def canonical(self, params: Any) -> str | None:  # noqa: ANN401
        raise RuntimeError(_HOST_IN_ERROR)


class TestResolvingAnActiveListing:
    async def test_a_failure_while_resolving_it_is_the_constant_503(self) -> None:
        with _with_listing(_RaisingListing()), pytest.raises(HTTPException) as refused:
            await _call(_ok_service(), request=_request({"k": "1"}))
        assert refused.value.status_code == 503 and refused.value.detail == LISTING_UNAVAILABLE_DETAIL

    async def test_a_failed_signed_cursor_lookup_is_the_constant_503(self) -> None:
        service = _ok_service()
        service.cursor_ext.side_effect = RuntimeError("signing key read failed")
        with _with_listing(StubListing()), pytest.raises(HTTPException) as refused:
            await _call(service, request=_request(), cursor="signed.cursor")
        assert refused.value.status_code == 503 and refused.value.detail == LISTING_UNAVAILABLE_DETAIL
        service.get_nodes.assert_not_awaited()

    async def test_a_cursor_lookup_failure_before_the_listing_is_known_active_is_the_constant_503(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from app.utils import error_class
        from tests.support.log_capture import failure_line

        # The hook cannot know a signed cursor's ext before it is read: it is inactive until it is given one.
        def hook(*_: object, cursor_ext: str | None = None) -> StubListing:
            return StubListing(active=cursor_ext is not None)

        exc = RuntimeError(_HOST_IN_ERROR)
        service = _ok_service()
        service.cursor_ext.side_effect = exc
        caplog.set_level(logging.DEBUG)
        with patch.object(edition_services, "knowledge_hub_listing", AsyncMock(side_effect=hook)), \
                pytest.raises(HTTPException) as refused:
            await _call(service, request=_request(), cursor="signed.cursor")
        assert refused.value.status_code == 503 and refused.value.detail == LISTING_UNAVAILABLE_DETAIL
        service.get_nodes.assert_not_awaited()
        cls = error_class.classify_error(exc)
        failure_line(caplog.records, "knowledge_hub.listing.failed", cls, error_class.level_for(cls), "secret-host",
                     handler="_constant_unavailable")

    async def test_a_malformed_ext_on_an_inactive_hook_stays_a_400(self) -> None:
        with _with_listing(StubListing(active=False)), pytest.raises(HTTPException) as refused:
            await _call(_ok_service(), request=_request({"k": "bad"}), cursor="signed.cursor")
        assert refused.value.status_code == 400

    @pytest.mark.parametrize("age", [EXT_CURSOR_MAX_AGE + 5, None])
    async def test_a_bounded_cursor_with_an_ext_past_its_age_or_unstamped_is_a_400(self, age: int | None) -> None:
        payload: dict[str, object] = {"m": "search", "n": 20, "c": None, "p": 1, "s": 20,
                                      "f": {"listing_ext": "1"}, "b": kh_bounded.bound_key(None)}
        if age is not None:
            payload["t"] = int(time.time()) - age
        token = "lim1." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        service = _ok_service()
        with _with_listing(StubListing()), pytest.raises(HTTPException) as refused:
            await _call(service, request=_request(), cursor=token)
        assert refused.value.status_code == 400 and refused.value.detail == DIFFERENT_LISTING
        service.get_nodes.assert_not_awaited()

    def test_a_bounded_cursor_is_stamped_only_when_it_carries_an_ext(self) -> None:
        bound = kh_bounded.bound_key(None)
        stamped = decode_bounded_cursor(encode_bounded_cursor("search", 1, params={"listing_ext": "1"}, bound=bound))
        assert abs(stamped.issued_at - time.time()) < 5
        assert decode_bounded_cursor(encode_bounded_cursor("search", 1, params={"q": "ab"}, bound=bound)).issued_at == 0
        for bad in (True, -1, "1"):
            raw = json.dumps({"m": "search", "n": 1, "t": bad})
            with pytest.raises(ValueError):
                decode_bounded_cursor("lim1." + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("="))

    async def test_a_plain_bounded_cursor_resumed_with_an_ext_is_a_400(self) -> None:
        token = encode_bounded_cursor("browse", 5, params={"q": "ab"}, bound=kh_bounded.bound_key(None))
        service = _ok_service()
        with _with_listing(StubListing()), pytest.raises(HTTPException) as refused:
            await _call(service, request=_request({"k": "1"}), cursor=token)
        assert refused.value.status_code == 400 and refused.value.detail == DIFFERENT_LISTING
        service.get_nodes.assert_not_awaited()

    async def test_a_bounded_cursor_with_the_same_ext_still_resumes(self) -> None:
        token = encode_bounded_cursor("search", 5, params={"q": "ab", "listing_ext": "1"}, bound=kh_bounded.bound_key(None), parent=(None, None))
        service = _ok_service()
        with _with_listing(StubListing()):
            await _call(service, request=_request({"k": "1"}), cursor=token)
        assert service.get_nodes.await_args.kwargs["outer_ext"] == "1"


class TestExtReachesNoProvider:
    async def test_a_browse_page_gives_the_provider_no_ext_and_keeps_it_in_the_cursor(self, service: KnowledgeHubService) -> None:
        result = await _page(service, listing=StubListing(), ext="e1")
        call = service.graph_provider.get_knowledge_hub_connector_page_v3.await_args.kwargs
        assert "ext" not in call["filters"]
        assert decode(result.pagination.nextCursor, SECRET, expected_user_id="u1", expected_org_id="o1").filters["ext"] == "e1"
        await _page(service, listing=StubListing(), cursor=result.pagination.nextCursor)
        assert "ext" not in service.graph_provider.get_knowledge_hub_connector_page_v3.await_args.kwargs["filters"]

    async def test_global_search_gives_no_provider_ext_and_keeps_it_in_the_cursor(self) -> None:
        from app.connectors.sources.localKB.handlers.kh_search import search_page

        calls: list[dict] = []

        class Provider:
            async def get_knowledge_hub_access_v3(self, *, user_key: str, org_id: str, **_: Any) -> dict:  # noqa: ANN401
                return {"grantee_ids": [user_key], "gated_app_ids": ["a1"], "by_connector": {"a1": ["g"]}}

            async def name_knowledge_hub_parents(self, *a: Any, **k: Any) -> None:  # noqa: ANN401
                return None

            async def get_knowledge_hub_connector_page_v3(self, **kwargs: Any) -> dict:  # noqa: ANN401
                calls.append(kwargs)
                rows = [{"id": f"r{i}", "name": f"n{i}", "sortKey": f"n{i}", "nullRank": 0, "nodeType": "record", "parentId": "p"}
                        for i in range(3)]
                return {"rows": rows[: kwargs["limit"]], "hasMore": True, "total": 3, "counts": {"record": 3}}

        page = await search_page(Provider(), user_key="uk", user_id="u1", org_id="o1", secret="s", limit=2,
                                 filters={"search_query": "ab", "ext": "e1"}, sort_field="name", sort_dir="ASC")
        assert calls and all("ext" not in c["filters"] for c in calls)
        assert decode(page.next_cursor, "s").filters["ext"] == "e1"
        await search_page(Provider(), user_key="uk", user_id="u1", org_id="o1", secret="s", limit=2,
                          cursor_token=page.next_cursor, sort_field="name", sort_dir="ASC")
        assert all("ext" not in c["filters"] for c in calls)


class TestActiveListingFailuresAreClassified:
    async def test_a_service_failure_is_one_text_free_failure_line(
        self, service: KnowledgeHubService, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from app.utils import error_class
        from tests.support.log_capture import failure_line

        exc = RuntimeError("bolt://secret-host")
        service.graph_provider.get_knowledge_hub_connector_page_v3.side_effect = exc
        caplog.set_level(logging.DEBUG, logger=service.logger.name)
        service.logger.setLevel(logging.DEBUG)
        result = await _page(service, listing=StubListing(), ext="e1")
        assert result.errorCode == 503
        cls = error_class.classify_error(exc)
        failure_line(caplog.records, "knowledge_hub.listing.failed", cls, error_class.level_for(cls), "secret-host",
                     handler="get_nodes")

    async def test_a_router_failure_is_logged_once_before_the_constant_503(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.utils import error_class
        from tests.support.log_capture import failure_line

        caplog.set_level(logging.DEBUG)
        with _with_listing(_RaisingListing()), pytest.raises(HTTPException) as refused:
            await _call(_ok_service(), request=_request({"k": "1"}))
        assert refused.value.status_code == 503
        cls = error_class.classify_error(RuntimeError("x"))
        failure_line(caplog.records, "knowledge_hub.listing.failed", cls, error_class.level_for(cls), "secret-host",
                     handler="_constant_unavailable")

    async def test_a_provider_failure_through_the_route_is_logged_once(
        self, service: KnowledgeHubService, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from app.utils import error_class
        from tests.support.log_capture import failure_line

        exc = RuntimeError(_HOST_IN_ERROR)
        service.graph_provider.get_knowledge_hub_connector_page_v3.side_effect = exc
        caplog.set_level(logging.DEBUG)
        service.logger.setLevel(logging.DEBUG)
        with _with_listing(StubListing()), pytest.raises(HTTPException) as refused:
            await _call(service, request=_request({"k": "1"}),
                        parent_id="5b1c2d3e-4f50-4617-8899-aabbccddeeff", parent_type="recordGroup")
        assert refused.value.status_code == 503 and refused.value.detail == LISTING_UNAVAILABLE_DETAIL
        cls = error_class.classify_error(exc)
        failure_line(caplog.records, "knowledge_hub.listing.failed", cls, error_class.level_for(cls), "secret-host",
                     handler="get_nodes")
        assert not [r for r in caplog.records if r.funcName == "_constant_unavailable"]   # the router adds no second line

    async def test_a_permission_check_outage_is_logged_once_before_the_constant_503(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from app.api import connection_limit
        from app.exceptions.graph_db_exceptions import (
            PermissionVerificationUnavailableError,
        )
        from app.utils import error_class
        from tests.support.log_capture import failure_line

        async def _graph_down() -> set[str]:
            raise PermissionVerificationUnavailableError() from RuntimeError(_HOST_IN_ERROR)

        async def _outside(*_: object) -> set[str]:
            return await connection_limit._resolved(_graph_down())   # the real 503, made from the outage

        monkeypatch.setattr(knowledge_hub_router, "ids_outside_connection", _outside)
        caplog.set_level(logging.DEBUG)
        with _with_listing(StubListing()), pytest.raises(HTTPException) as refused:
            await _call(_ok_service(), request=_request({"k": "1"}))
        assert refused.value.status_code == 503 and refused.value.detail == LISTING_UNAVAILABLE_DETAIL
        cls = error_class.classify_error(PermissionVerificationUnavailableError())
        failure_line(caplog.records, "knowledge_hub.listing.failed", cls, error_class.level_for(cls), "secret-host",
                     handler="_constant_unavailable")
