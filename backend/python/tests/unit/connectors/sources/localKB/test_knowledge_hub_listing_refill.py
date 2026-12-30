"""The Knowledge Hub listing refill: while a listing extension is active, every request is read through one function that
keeps only the rows the extension admits, and without an extension nothing differs from a listing that has none.

Rows: no-hook parity (golden), every path refilled (admit-nothing stub, with a leaking control), the refill itself, cursor
refusals, the anchor (no row twice or lost across pages), page 2 below a parent by cursor alone, a deeply nested cursor.
"""

from __future__ import annotations

import base64
import contextlib
import json
import random
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import edition_config, edition_services
from app.connectors.sources.localKB.api import knowledge_hub_router
from app.connectors.sources.localKB.api.knowledge_hub_models import (
    BreadcrumbItem,
    KnowledgeHubNodesResponse,
    NodeItem,
    NodeType,
    OriginType,
    PaginationInfo,
)
from app.connectors.sources.localKB.api.knowledge_hub_router import (
    REFILL_BATCH,
    REFILL_SCAN_ROWS,
    _handle_get_nodes,
)
from app.connectors.sources.localKB.handlers import kh_bounded
from app.connectors.sources.localKB.handlers.kh_bounded import (
    Position,
    bound_key,
    decode_bounded_cursor,
    encode_bounded_cursor,
    read_inside,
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
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

DIFFERENT_LISTING = "Invalid cursor: issued for a different listing"
TOO_LARGE = "This view has too many records to list at once. Open a folder, or narrow by search."
PARENT = "11111111-1111-4111-8111-111111111111"
BASE_ARGS: dict[str, Any] = {
    "parent_id": None, "parent_type": None, "only_containers": False, "page": 1, "limit": 50,
    "sort_by": "name", "sort_order": "asc", "q": None, "node_types": None, "record_types": None,
    "origins": None, "connector_ids": None, "indexing_status": None, "created_at": None,
    "updated_at": None, "size": None, "flattened": None, "include": None, "cursor": None,
}


def _item(i: int) -> NodeItem:
    return NodeItem(id=f"r{i}", name=f"n{i}", nodeType=NodeType.RECORD, origin=OriginType.COLLECTION,
                    createdAt=1, updatedAt=1, hasChildren=False)


class Source:
    """The service's search pages over ``n`` rows: ``get_nodes`` hands out ``limit`` rows from the cursor ``c<offset>``.
    ``empty_when(call_number, offset)`` makes a call answer the empty scan-budget page (no rows, ``hasNext``, the cursor it
    started from)."""

    def __init__(
        self, n: int, *, empty_when: Callable[[int, int], bool] | None = None, crumbs: bool = False,
        preparing: bool | set[int] = False, not_ready: list[str] | dict[int, list[str]] | None = None,
    ) -> None:
        self.renewed: list[str] = []
        self.n = n
        self.calls: list[dict[str, Any]] = []
        self.empty_when = empty_when
        self.crumbs = crumbs
        self.preparing, self.not_ready = preparing, not_ready
        self.cursor_ext = AsyncMock(return_value=None)
        self.config_service = MagicMock(get_config=AsyncMock(return_value={}))     # nothing saved

    def _says_preparing(self) -> bool:
        return len(self.calls) in self.preparing if isinstance(self.preparing, set) else bool(self.preparing)

    def _not_ready(self) -> list[str] | None:
        return self.not_ready.get(len(self.calls)) if isinstance(self.not_ready, dict) else self.not_ready

    async def renewed_cursor(self, cursor: str, user_id: str, org_id: str) -> str:
        self.renewed.append(cursor)
        return cursor

    async def get_nodes(self, **kw: Any) -> KnowledgeHubNodesResponse:  # noqa: ANN401
        self.calls.append(kw)
        cursor = kw.get("cursor")
        # a cursor that is not one of ours (the raw token of a bounded cursor) reads from the start
        offset = int(cursor[1:]) if cursor and cursor[:1] == "c" and cursor[1:].isdigit() else 0
        limit = kw["limit"]
        if self.empty_when and self.empty_when(len(self.calls), offset):
            rows, nxt = [], offset
        else:
            rows = [_item(i) for i in range(offset, min(offset + limit, self.n))]
            nxt = offset + len(rows)
        has_next = nxt < self.n
        return KnowledgeHubNodesResponse(
            success=True, items=rows, preparing=True if self._says_preparing() else None, notReady=self._not_ready(),
            breadcrumbs=[BreadcrumbItem(id="b1", name="B", nodeType="recordGroup")] if self.crumbs else None,
            pagination=PaginationInfo(limit=limit, totalItems=self.n, hasNext=has_next, hasPrev=False,
                                      nextCursor=f"c{nxt}" if has_next else None),
        )


class Listing(KnowledgeHubListing):
    """An active listing extension that admits the rows ``rule(item)`` says."""

    active = True

    def __init__(self, rule: Any = lambda item: False) -> None:  # noqa: ANN401
        self.rule = rule
        self.seen_batches: list[int] = []

    def canonical(self, params: Any) -> str | None:  # noqa: ANN401
        return params.get("k") if hasattr(params, "get") else None

    async def prepare(self, ext: str) -> object:
        return {}

    @contextlib.contextmanager
    def boundary(self):  # noqa: ANN201
        yield

    @contextlib.asynccontextmanager
    async def scope(self, prepared: object):  # noqa: ANN201
        yield

    def deadline_seconds(self) -> float | None:
        return 50.0

    async def admits(self, items: Any) -> frozenset[str]:  # noqa: ANN401
        self.seen_batches.append(len(items))
        return frozenset(item.id for item in items if self.rule(item))

    def unavailable(self) -> HTTPException:
        return listing_unavailable()


def _request(query_params: dict[str, str] | None = None) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "user-1", "orgId": "org-1", "role": "member"}
    request.app.state.graph_provider = MagicMock()
    request.query_params = query_params or {}
    return request


def _with_listing(listing: Any) -> Any:  # noqa: ANN401
    return patch.object(edition_services, "knowledge_hub_listing", AsyncMock(return_value=listing))


async def _call(service: Any, request: MagicMock | None = None, **over: Any) -> Any:  # noqa: ANN401
    return await _handle_get_nodes(request=request or _request(), knowledge_hub_service=service, **{**BASE_ARGS, **over})


def _token(payload: dict[str, Any]) -> str:
    return "lim1." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def _lim1(**over: object) -> dict[str, Any]:
    base: dict[str, Any] = {"m": "search", "n": 0, "c": "c200", "p": 2, "s": 0, "f": {"listing_ext": "1"},
                            "b": bound_key(None), "t": int(time.time()), "o": [None, None]}
    return {**base, **over}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(knowledge_hub_router, "ids_outside_connection", AsyncMock(return_value=set()))
    monkeypatch.setattr(knowledge_hub_router, "refuse_outside_connection", AsyncMock())


def _limited(monkeypatch: pytest.MonkeyPatch, limit: dict[str, list[str]]) -> None:
    monkeypatch.setattr(knowledge_hub_router, "connection_limit", lambda user: limit)
    monkeypatch.setattr(knowledge_hub_router, "connection_apps", AsyncMock(return_value=(frozenset({"a"}), frozenset())))


def _tripwires(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*a: Any, **k: Any) -> None:  # noqa: ANN401
        raise AssertionError("a branch that does not admit through the listing was reached")

    monkeypatch.setattr(knowledge_hub_router, "_root_inside_connection", boom)
    monkeypatch.setattr(knowledge_hub_router, "_named_root", boom)


# ---------------------------------------------------------------- with no hook, nothing differs

class TestNoHookIsMain:
    """Golden: these pass on the tree before the refill and after it."""

    @pytest.fixture(autouse=True)
    def _no_hook(self) -> Iterator[None]:
        # The default hook's answer, so these hold in a build that installs its own listing hook too.
        with patch.object(edition_services, "knowledge_hub_listing", AsyncMock(return_value=NO_LISTING)):
            yield

    async def test_a_plain_root_is_one_service_call_with_the_kwargs_it_always_had(self) -> None:
        source = Source(3)
        result = await _call(source)
        assert len(source.calls) == 1
        assert not {"listing", "ext", "outer_ext", "within_app_ids"} & set(source.calls[0])
        assert source.calls[0]["flattened"] is None and source.calls[0]["cursor"] is None
        assert [i.id for i in result.items] == ["r0", "r1", "r2"]

    @pytest.mark.parametrize("payload", [
        {"m": "search", "n": 0, "c": "c200", "p": 2, "s": 0, "b": bound_key(None)},
        {"m": "browse", "n": 0, "b": bound_key(None)},
        {"m": "search", "n": 0, "c": None, "f": {"listing_ext": "1"}, "t": 1, "b": bound_key(None), "a": "r9"},
    ])
    async def test_a_lim1_cursor_below_a_parent_goes_to_the_service_as_it_was(self, payload: dict) -> None:
        source = Source(3)
        token = _token(payload)
        await _call(source, parent_id=PARENT, cursor=token)
        assert source.calls[0]["cursor"] == token and source.calls[0]["parent_id"] == PARENT
        assert "listing" not in source.calls[0]

    async def test_the_same_when_the_hook_answers_no_listing_to_the_cursors_ext(self) -> None:
        source = Source(3)
        token = _token(_lim1())
        factory = AsyncMock(return_value=NO_LISTING)
        with patch.object(edition_services, "knowledge_hub_listing", factory):
            await _call(source, parent_id=PARENT, cursor=token)
        assert source.calls[0]["cursor"] == token
        assert factory.await_args_list[0].kwargs["cursor_ext"] == "1"       # peeked, nothing trusted

    @pytest.mark.parametrize("q", [None, "a"])
    @pytest.mark.parametrize("mode", ["named", "bogus"])
    async def test_a_forged_mode_at_the_root_is_the_same_400_whatever_q_says(self, mode: str, q: str | None) -> None:
        source = Source(3)
        with pytest.raises(HTTPException) as refused:
            await _call(source, cursor=_token(_lim1(m=mode)), q=q)
        assert refused.value.status_code == 400 and refused.value.detail == DIFFERENT_LISTING
        assert source.calls == []

    async def test_a_forged_named_cursor_below_a_parent_reaches_the_service_untouched(self) -> None:
        source = Source(3)
        token = _token(_lim1(m="named"))
        await _call(source, parent_id=PARENT, cursor=token, q="ab")
        assert source.calls[0]["cursor"] == token

    async def test_no_cursor_carries_an_anchor_without_an_extension(self) -> None:
        position = Position("c1", 2, 3, anchor="r9")
        assert "a" not in json.loads(base64.urlsafe_b64decode(encode_bounded_cursor("search", 1, position, {"q": "ab"})[5:] + "=="))
        # and one that names an anchor with no extension has it ignored on the way in
        token = _token({"m": "search", "n": 1, "c": "c1", "a": "r9", "b": bound_key(None)})
        assert decode_bounded_cursor(token).position.anchor is None


# Outside the class: the check reads the installed hook itself, which the class's fixture replaces.
async def test_the_edition_startup_check_is_a_no_op() -> None:
    assert edition_config.check_knowledge_hub_listing() is None


# ---------------------------------------------------------------- RecursionError

class TestNestedCursor:
    # Python 3.12.12's json reads 5,000 levels without error and raises RecursionError at 10,000: 20,000 is past it on 3.12.
    DEPTH = 20_000

    @staticmethod
    def _nested(depth: int) -> str:
        return "lim1." + base64.urlsafe_b64encode(("[" * depth + "]" * depth).encode()).decode().rstrip("=")

    def test_the_depth_used_really_raises_recursion_error_here(self) -> None:
        # Guards the tests below: on a Python that parses this deep they would pass for the wrong reason.
        with pytest.raises(RecursionError):
            json.loads("[" * self.DEPTH + "]" * self.DEPTH)

    def test_decoding_it_is_a_value_error_like_any_unreadable_cursor(self) -> None:
        with pytest.raises(ValueError):
            decode_bounded_cursor(self._nested(self.DEPTH))

    async def test_at_the_root_it_is_a_400_never_a_500(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await _call(Source(1), cursor=self._nested(self.DEPTH))
        assert refused.value.status_code == 400 and refused.value.detail == DIFFERENT_LISTING

    async def test_below_a_parent_with_a_hook_it_is_a_400(self) -> None:
        source = Source(1)
        with _with_listing(Listing()), pytest.raises(HTTPException) as refused:
            await _call(source, parent_id=PARENT, cursor=self._nested(self.DEPTH))
        assert refused.value.status_code == 400
        assert source.calls == []

    async def test_below_a_parent_without_a_hook_it_is_not_read_at_all(self) -> None:
        source = Source(1)
        token = self._nested(self.DEPTH)
        await _call(source, parent_id=PARENT, cursor=token)
        assert source.calls[0]["cursor"] == token


# ---------------------------------------------------------------- every path is refilled

PATHS = {
    "plain root": ({}, {}),
    "parent": ({"parent_id": PARENT}, {}),
    "search at the root": ({"q": "nn"}, {}),
    "whole-app limit": ({}, {"apps": ["a"]}),
    "limited root below apps": ({}, {"apps": ["a"], "recordGroups": ["g"], "records": ["f"]}),
    "limited search": ({"q": "nn"}, {"apps": ["a"], "recordGroups": ["g"], "records": ["f"]}),
}


class TestEveryPathIsRefilled:
    @pytest.mark.parametrize("name", PATHS)
    async def test_an_admit_nothing_listing_lists_nothing_from_the_source(self, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        over, limit = PATHS[name]
        if limit:
            _limited(monkeypatch, limit)
        _tripwires(monkeypatch)
        source, listing = Source(150), Listing()
        with _with_listing(listing):
            result = await _call(source, request=_request({"k": "1"}), **over)
        assert result.items == []
        assert all(call["flattened"] is True and call["limit"] == REFILL_BATCH for call in source.calls)
        assert all("listing" in call for call in source.calls)
        if limit:
            assert all(call["within_app_ids"] == frozenset({"a"}) for call in source.calls)

    @pytest.mark.parametrize("name", PATHS)
    async def test_only_the_admitted_rows_are_listed(self, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        over, limit = PATHS[name]
        if limit:
            _limited(monkeypatch, limit)
        _tripwires(monkeypatch)
        with _with_listing(Listing(lambda item: item.id in {"r3", "r7"})):
            result = await _call(Source(150), request=_request({"k": "1"}), **over)
        assert [i.id for i in result.items] == ["r3", "r7"]

    async def test_the_limit_still_applies_to_what_the_listing_admits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _limited(monkeypatch, {"apps": ["a"]})
        monkeypatch.setattr(knowledge_hub_router, "ids_outside_connection", AsyncMock(side_effect=lambda *a: {"r3"} & set(a[-1])))
        with _with_listing(Listing(lambda item: item.id in {"r3", "r7"})):
            result = await _call(Source(150), request=_request({"k": "1"}))
        assert [i.id for i in result.items] == ["r7"]

    @pytest.mark.parametrize(("over", "why"), [
        ({"cursor": "signed.cursor"}, "a cursor that is not a bounded one, at the root"),
        ({"cursor": "signed.cursor", "parent_id": PARENT}, "the same below a parent"),
        ({"cursor": _token(_lim1(m="browse"))}, "a forged browse cursor"),
        ({"cursor": _token(_lim1(m="named", o=[PARENT, "recordGroup"])), "parent_id": PARENT}, "a named cursor below a parent"),
        ({"cursor": _token(_lim1(m="named", f={"listing_ext": "1", "q": "ab"}))}, "a named cursor that carries a search"),
        ({"page": 2}, "page 2 without a cursor"),
        ({"page": 2, "parent_id": PARENT}, "page 2 below a parent"),
    ])
    async def test_every_other_way_in_is_a_400_before_any_read(self, over: dict, why: str) -> None:
        source = Source(150)
        with _with_listing(Listing(lambda item: True)), pytest.raises(HTTPException) as refused:
            await _call(source, request=_request({"k": "1"}), **over)
        assert refused.value.status_code == 400, why
        assert source.calls == [], why

    async def test_a_leaking_build_is_caught_by_these_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Control: with today's branches (the service's page returned as it is) the admit-nothing check fails."""

        async def today(request: Any, service: Any, query: dict, listing: Any, **kw: Any) -> Any:  # noqa: ANN401
            return await service.get_nodes(**query)

        monkeypatch.setattr(knowledge_hub_router, "_listing_refill", today)
        with _with_listing(Listing()):
            result = await _call(Source(150), request=_request({"k": "1"}))
        assert len(result.items) > 0


# ---------------------------------------------------------------- the refill

class TestRefill:
    async def _walk(self, source: Source, listing: Listing, **over: Any) -> tuple[list[str], int]:  # noqa: ANN401
        ids: list[str] = []
        cursor, pages = None, 0
        while True:
            with _with_listing(listing):
                page = await _call(source, request=_request({"k": "1"}), cursor=cursor, **over)
            ids += [i.id for i in page.items]
            pages += 1
            assert pages < 500
            if not page.pagination.hasNext:
                return ids, pages
            assert page.pagination.totalCapped is True and page.pagination.nextCursor
            cursor = page.pagination.nextCursor

    async def test_pages_fill_across_batches_and_walk_to_the_end_once_each(self) -> None:
        source = Source(2400)
        wanted = [f"r{i}" for i in range(2400) if i % 10 == 0]
        ids, pages = await self._walk(source, Listing(lambda item: int(item.id[1:]) % 10 == 0))
        assert ids == wanted and pages == 5
        assert all(call["limit"] == REFILL_BATCH for call in source.calls)

    async def test_a_request_reads_at_most_c_rows(self) -> None:
        source = Source(10_000)
        with _with_listing(Listing(lambda item: int(item.id[1:]) % 400 == 399)):
            page = await _call(source, request=_request({"k": "1"}))
        assert len(source.calls) == REFILL_SCAN_ROWS // REFILL_BATCH == 6
        assert [i.id for i in page.items] == ["r399", "r799", "r1199"]
        assert page.pagination.hasNext and page.pagination.totalCapped

    async def test_the_end_of_the_source_is_an_exact_total(self) -> None:
        with _with_listing(Listing(lambda item: item.id in {"r1", "r2"})):
            page = await _call(Source(100), request=_request({"k": "1"}))
        assert not page.pagination.hasNext and page.pagination.totalCapped is False
        assert page.pagination.totalItems == 2 and page.pagination.nextCursor is None

    async def test_page_one_with_c_rows_read_and_none_kept_is_the_422_with_the_fixed_text(self) -> None:
        with _with_listing(Listing()), pytest.raises(HTTPException) as refused:
            await _call(Source(5000), request=_request({"k": "1"}))
        assert refused.value.status_code == 422 and refused.value.detail == TOO_LARGE

    async def test_a_cursor_page_never_answers_422(self) -> None:
        with _with_listing(Listing()):
            page = await _call(Source(5000), request=_request({"k": "1"}), cursor=_token(_lim1(c="c0", p=1)))
        assert page.items == [] and page.pagination.hasNext and page.pagination.nextCursor

    async def test_empty_scan_budget_pages_are_an_empty_page_with_a_cursor_not_a_422(self) -> None:
        source = Source(5000, empty_when=lambda call, offset: call % 2 == 0)
        with _with_listing(Listing()):
            page = await _call(source, request=_request({"k": "1"}))
        assert page.items == [] and page.pagination.hasNext is True and page.pagination.totalCapped is True
        assert page.pagination.nextCursor

    async def test_a_short_source_with_nothing_admitted_is_an_empty_final_page(self) -> None:
        with _with_listing(Listing()):
            page = await _call(Source(300), request=_request({"k": "1"}))
        assert page.items == [] and page.pagination.hasNext is False

    async def test_the_422_passes_the_constant_503_wrapper_unchanged(self) -> None:
        with _with_listing(Listing()), pytest.raises(HTTPException) as refused:
            await _call(Source(5000), request=_request({"k": "1"}))
        assert refused.value.detail != LISTING_UNAVAILABLE_DETAIL and refused.value.headers is None

    async def test_breadcrumbs_come_from_the_first_batch_and_counts_and_typed_records_are_not_copied(self) -> None:
        source = Source(3000, crumbs=True)
        with _with_listing(Listing(lambda item: item.id in {"r3"} or int(item.id[1:]) > 900)):
            page = await _call(source, request=_request({"k": "1"}), include="breadcrumbs,counts,exactTotal", limit=2)
        assert [c.id for c in page.breadcrumbs] == ["b1"]
        assert page.counts is None and page.typed_records is None
        assert source.calls[0]["include"] == ["breadcrumbs"]
        assert all(call["include"] is None for call in source.calls[1:])

    async def test_the_internal_read_keeps_the_ext_and_the_service_keeps_its_age_check(self) -> None:
        source = Source(1000)
        ids, pages = await self._walk(source, Listing(lambda item: int(item.id[1:]) % 100 == 0))
        assert ids == [f"r{i}" for i in range(0, 1000, 100)]
        assert all(call["ext"] == "1" and "listing" in call and "ext_age_by_caller" not in call for call in source.calls)

    async def test_the_service_cursor_a_page_hands_on_is_renewed(self) -> None:
        source = Source(1000)
        with _with_listing(Listing(lambda item: int(item.id[1:]) % 100 == 0)):
            first = await _call(source, request=_request({"k": "1"}), limit=3)
            await _call(source, request=_request({"k": "1"}), limit=3, cursor=first.pagination.nextCursor)
        assert source.renewed and all(token.startswith("c") for token in source.renewed)

    async def test_a_cursor_the_service_refuses_to_renew_is_a_400(self) -> None:
        source = Source(1000)
        with _with_listing(Listing(lambda item: int(item.id[1:]) % 100 == 0)):
            first = await _call(source, request=_request({"k": "1"}), limit=3)
            source.renewed_cursor = AsyncMock(side_effect=BrowseRequestError("Invalid cursor: expired", 400))
            with pytest.raises(HTTPException) as refused:
                await _call(source, request=_request({"k": "1"}), limit=3, cursor=first.pagination.nextCursor)
        assert refused.value.status_code == 400

    async def test_the_bounded_cursors_own_age_still_applies(self) -> None:
        source = Source(1000)
        with _with_listing(Listing()):
            aged = _token(_lim1(t=int(time.time()) - EXT_CURSOR_MAX_AGE - 5))
            with pytest.raises(HTTPException) as refused:
                await _call(source, request=_request({"k": "1"}), cursor=aged)
        assert refused.value.status_code == 400 and source.calls == []

    async def test_preparing_from_any_batch_reaches_the_page(self) -> None:
        source = Source(1000, preparing={3})
        with _with_listing(Listing(lambda item: item.id == "r5")):
            page = await _call(source, request=_request({"k": "1"}))
        assert page.preparing is True

    async def test_not_ready_sources_are_the_union_over_the_batches_read(self) -> None:
        source = Source(1000, not_ready={1: ["appA"], 3: ["appB", "appA"], 5: ["appC"]})
        with _with_listing(Listing(lambda item: item.id == "r5")):
            page = await _call(source, request=_request({"k": "1"}))
        assert page.notReady == ["appA", "appB", "appC"]

    async def test_a_source_that_says_neither_leaves_both_unset(self) -> None:
        with _with_listing(Listing(lambda item: item.id == "r5")):
            page = await _call(Source(1000), request=_request({"k": "1"}))
        assert page.preparing is None and page.notReady is None

    async def test_a_source_still_being_prepared_is_an_empty_page_that_says_so(self) -> None:
        with _with_listing(Listing(lambda item: True)):
            page = await _call(Source(0, preparing=True), request=_request({"k": "1"}))
        assert page.items == [] and page.preparing is True and page.pagination.hasNext is False

    async def test_the_counts_are_given_only_when_one_read_covered_the_whole_answer(self) -> None:
        with _with_listing(Listing(lambda item: item.id in {"r1", "r2"})):
            page = await _call(Source(100), request=_request({"k": "1"}), include="counts")
        assert page.counts is not None and page.counts.total == 2


# ---------------------------------------------------------------- cursor refusals

class TestCursorRefusals:
    async def _is_400(self, token: str, **over: Any) -> None:  # noqa: ANN401
        source = Source(500)
        with _with_listing(Listing(lambda item: True)), pytest.raises(HTTPException) as refused:
            await _call(source, request=_request(), cursor=token, **over)
        assert refused.value.status_code == 400
        assert source.calls == []

    @pytest.mark.parametrize("edit", [
        {"n": -1}, {"n": "1"}, {"p": 0}, {"s": -1}, {"c": 7}, {"f": {"listing_ext": 1}},
        {"f": {"nope": "x"}}, {"b": "0" * 16}, {"b": None}, {"m": "browse"}, {"m": "x"},
        {"t": int(time.time()) - EXT_CURSOR_MAX_AGE - 5}, {"t": None}, {"t": True},
    ])
    async def test_a_tampered_cursor_is_a_400(self, edit: dict) -> None:
        payload = _lim1(**edit)
        if edit.get("t", 1) is None:
            del payload["t"]
        if edit.get("b", 1) is None:
            payload["b"] = None
        await self._is_400(_token(payload))

    @pytest.mark.parametrize("anchor", [5, "", None, ["x"], {"x": 1}])
    def test_a_malformed_anchor_is_no_anchor_and_never_a_decode_failure(self, anchor: object) -> None:
        assert decode_bounded_cursor(_token(_lim1(a=anchor))).position.anchor is None

    @pytest.mark.parametrize("anchor", [5, ""])
    async def test_with_no_hook_the_requests_own_validation_answers_before_a_malformed_anchor(self, anchor: object) -> None:
        with pytest.raises(HTTPException) as refused:
            await _call(Source(3), cursor=_token(_lim1(a=anchor)), include="bogus")
        assert refused.value.status_code == 400 and refused.value.detail.startswith("Invalid include")

    async def test_an_ext_that_is_not_the_requests_is_a_400(self) -> None:
        source = Source(500)
        with _with_listing(Listing(lambda item: True)), pytest.raises(HTTPException) as refused:
            await _call(source, request=_request({"k": "2"}), cursor=_token(_lim1()))
        assert refused.value.status_code == 400
        assert source.calls == []

    async def test_a_bounded_cursor_without_an_ext_cannot_resume_an_extended_listing(self) -> None:
        payload = _lim1()
        payload["f"] = {"q": "ab"}
        payload.pop("t")
        source = Source(500)
        with _with_listing(Listing(lambda item: True)), pytest.raises(HTTPException) as refused:
            await _call(source, request=_request({"k": "1"}), cursor=_token(payload))
        assert refused.value.status_code == 400

    async def test_a_cursor_for_another_limit_is_a_400(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _limited(monkeypatch, {"apps": ["a"]})
        await self._is_400(_token(_lim1()))        # issued with no limit

    async def test_an_edited_position_only_moves_within_what_is_admitted_again(self) -> None:
        """The cursor is not signed: editing n/p/s/a can skip or repeat rows, never admit one the listing does not."""
        listing = Listing(lambda item: int(item.id[1:]) % 2 == 0)
        with _with_listing(listing):
            page = await _call(Source(500), request=_request(), cursor=_token(_lim1(c="c100", p=2, s=7, a="r120", n=999)))
        assert page.items and all(int(i.id[1:]) % 2 == 0 for i in page.items)

    async def test_a_forged_issue_time_with_no_inner_cursor_resumes_from_the_start_and_is_not_a_control(self) -> None:
        """``t`` is a control only together with an inner signed cursor: every request prepares the listing again."""
        with _with_listing(Listing(lambda item: item.id == "r1")):
            page = await _call(Source(500), request=_request(), cursor=_token(_lim1(c=None, p=1)))
        assert [i.id for i in page.items] == ["r1"]


# ---------------------------------------------------------------- page 2 below a parent by cursor alone

class TestCursorIsBoundToItsParent:
    OTHER = "22222222-2222-4222-8222-222222222222"

    async def _first_page(self, **over: Any) -> str:  # noqa: ANN401
        with _with_listing(Listing(lambda item: int(item.id[1:]) % 400 == 399)):
            page = await _call(Source(5000), request=_request({"k": "1"}), **over)
        return page.pagination.nextCursor

    async def test_the_cursor_carries_the_parent_only_with_an_extension(self) -> None:
        under = decode_bounded_cursor(await self._first_page(parent_id=PARENT, parent_type="recordGroup"))
        assert under.parent == (PARENT, "recordGroup")
        assert decode_bounded_cursor(await self._first_page()).parent == (None, None)
        plain = decode_bounded_cursor(encode_bounded_cursor("search", 1, Position("c"), {"q": "ab"}, parent=(PARENT, None)))
        assert plain.parent is None and "o" not in json.loads(
            base64.urlsafe_b64decode(encode_bounded_cursor("search", 1, Position("c"), {"q": "ab"})[5:] + "=="))

    async def test_the_same_parent_resumes(self) -> None:
        token = await self._first_page(parent_id=PARENT)
        with _with_listing(Listing(lambda item: True)):
            page = await _call(Source(5000), request=_request({"k": "1"}), parent_id=PARENT, cursor=token)
        assert page.items

    @pytest.mark.parametrize("replay", [
        {"parent_id": OTHER},
        {},
        {"parent_id": PARENT, "parent_type": "folder"},
    ])
    async def test_another_parent_or_the_root_is_a_400_before_any_read(self, replay: dict) -> None:
        token = await self._first_page(parent_id=PARENT)
        source = Source(5000)
        with _with_listing(Listing(lambda item: True)), pytest.raises(HTTPException) as refused:
            await _call(source, request=_request({"k": "1"}), cursor=token, **replay)
        assert refused.value.status_code == 400 and source.calls == []

    async def test_a_root_cursor_replayed_under_a_parent_is_a_400(self) -> None:
        token = await self._first_page()
        source = Source(5000)
        with _with_listing(Listing(lambda item: True)), pytest.raises(HTTPException) as refused:
            await _call(source, request=_request({"k": "1"}), cursor=token, parent_id=PARENT)
        assert refused.value.status_code == 400 and source.calls == []

    async def test_a_cursor_with_an_extension_and_no_parent_is_refused(self) -> None:
        payload = _lim1()
        payload.pop("o")
        source = Source(500)
        with _with_listing(Listing(lambda item: True)), pytest.raises(HTTPException) as refused:
            await _call(source, request=_request({"k": "1"}), cursor=_token(payload))
        assert refused.value.status_code == 400 and source.calls == []


class TestPage2BelowAParent:
    async def test_the_cursor_alone_resumes_below_a_parent_when_the_hook_is_installed(self) -> None:
        source, listing = Source(500), Listing(lambda item: int(item.id[1:]) % 100 == 0)
        factory = AsyncMock(return_value=listing)
        with patch.object(edition_services, "knowledge_hub_listing", factory):
            page = await _call(source, request=_request(), parent_id=PARENT, cursor=_token(_lim1(o=[PARENT, None])))
        assert [i.id for i in page.items] == ["r200", "r300", "r400"]
        assert factory.await_args_list[0].kwargs["cursor_ext"] == "1"
        assert source.calls[0]["parent_id"] == PARENT and source.calls[0]["cursor"] == "c200"

    async def test_a_hook_that_cannot_answer_is_the_constant_503(self) -> None:
        factory = AsyncMock(side_effect=listing_unavailable())
        source = Source(500)
        with patch.object(edition_services, "knowledge_hub_listing", factory), pytest.raises(HTTPException) as refused:
            await _call(source, request=_request(), parent_id=PARENT, cursor=_token(_lim1(o=[PARENT, None])))
        assert refused.value.status_code == 503 and refused.value.detail == LISTING_UNAVAILABLE_DETAIL
        assert source.calls == []

    async def test_a_hook_that_answers_no_listing_leaves_the_cursor_to_the_service(self) -> None:
        source = Source(500)
        token = _token(_lim1())
        with patch.object(edition_services, "knowledge_hub_listing", AsyncMock(return_value=NO_LISTING)):
            await _call(source, request=_request(), parent_id=PARENT, cursor=token)
        assert source.calls[0]["cursor"] == token

    async def test_an_unreadable_token_asks_the_hook_with_no_ext_and_is_then_a_400(self) -> None:
        factory = AsyncMock(return_value=Listing())
        with patch.object(edition_services, "knowledge_hub_listing", factory), pytest.raises(HTTPException) as refused:
            await _call(Source(5), request=_request(), parent_id=PARENT, cursor="lim1.!!!")
        assert refused.value.status_code == 400
        assert factory.await_args_list[0].kwargs["cursor_ext"] is None


# ---------------------------------------------------------------- the anchor

BATCH = 200


class _Scripted:
    """A source of ``rows`` (ids) in batches of 200 whose fetch may answer the empty scan-budget page."""

    def __init__(self, rows: list[str], empty_rate: float, rng: random.Random) -> None:
        self.rows, self.empty_rate, self.rng = rows, empty_rate, rng
        self.scanned = 0

    async def fetch(self, at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
        start = int(at.cursor) if at.cursor else 0
        if start < len(self.rows) and self.rng.random() < self.empty_rate:
            items, nxt = [], start
        else:
            chunk = self.rows[start:start + BATCH]
            items, nxt = chunk, start + len(chunk)
        has_next = nxt < len(self.rows)
        return KnowledgeHubNodesResponse(
            success=True,
            items=[NodeItem(id=r, name=r, nodeType=NodeType.RECORD, origin=OriginType.COLLECTION, createdAt=1, updatedAt=1,
                            hasChildren=False) for r in items],
            pagination=PaginationInfo(limit=BATCH, totalItems=len(self.rows), hasNext=has_next, hasPrev=False,
                                      nextCursor=str(nxt) if has_next else None),
        )


async def _walk(rows: list[str], match: set[str], empty_rate: float, seed: int, *, anchored: bool, limit: int = 50) -> list[str]:
    source = _Scripted(rows, empty_rate, random.Random(seed))

    async def inside(ids: list[str]) -> set[str]:
        return set(ids) & match

    got: list[str] = []
    position: Position | None = Position()
    pages = 0
    while position is not None:
        read = await read_inside(source.fetch, inside, start=position, want=limit + 1, anchored=anchored)
        got += [item.id for item in read.kept[:limit]]
        position = read.after[limit - 1] if len(read.kept) > limit else read.stop
        # a position goes through a cursor between requests: only what the cursor keeps survives
        if position is not None:
            token = encode_bounded_cursor("search", 0, position, {"listing_ext": "1"})
            position = decode_bounded_cursor(token).position
        pages += 1
        assert pages < 20000
    return got


class _Keyset:
    """Pages of ``rows`` whose cursor names the last row read."""

    def __init__(self, rows: list[str]) -> None:
        self.rows = rows

    async def fetch(self, at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
        start = 0 if not at.cursor else next((i + 1 for i, r in enumerate(self.rows) if r == at.cursor), 0)
        chunk = self.rows[start:start + BATCH]
        more = start + len(chunk) < len(self.rows)
        return KnowledgeHubNodesResponse(
            success=True,
            items=[NodeItem(id=r, name=r, nodeType=NodeType.RECORD, origin=OriginType.COLLECTION, createdAt=1, updatedAt=1,
                            hasChildren=False) for r in chunk],
            pagination=PaginationInfo(limit=BATCH, totalItems=0, hasNext=more, hasPrev=False,
                                      nextCursor=chunk[-1] if more else None),
        )


async def _walk_keyset(
    rows: list[str], match: set[str], seed: int, *, anchored: bool, remove: str = "before skip",
) -> tuple[list[str], set[str]]:
    """Walk the pages through the cursor; between two requests, half the time, remove a row inside the batch the next
    request resumes in, before its skip point."""
    source, rng, gone = _Keyset(list(rows)), random.Random(seed), set()

    async def inside(ids: list[str]) -> set[str]:
        return set(ids) & match

    got: list[str] = []
    position: Position | None = Position()
    while position is not None:
        read = await read_inside(source.fetch, inside, start=position, want=51, anchored=anchored)
        got += [item.id for item in read.kept[:50]]
        position = read.after[49] if len(read.kept) > 50 else read.stop
        if position is None:
            break
        position = decode_bounded_cursor(encode_bounded_cursor("search", 0, position, {"listing_ext": "1"})).position
        if remove == "both":
            if position.skip and position.anchor in source.rows and rng.random() < 0.7:
                base = 0 if not position.cursor else source.rows.index(position.cursor) + 1
                gone.add(source.rows.pop(base + rng.randrange(0, position.skip)))
                source.rows.remove(position.anchor)
                gone.add(position.anchor)
        elif position.skip and rng.random() < 0.5:
            base = 0 if not position.cursor else source.rows.index(position.cursor) + 1
            gone.add(source.rows.pop(base + rng.randrange(0, position.skip)))
    return got, gone


class TestAnchor:
    @pytest.mark.parametrize("seed", [1, 2, 3])
    @pytest.mark.parametrize("empty_rate", [0.0, 0.3, 0.8])
    async def test_no_row_twice_none_lost_across_pages_whatever_the_empty_pages(self, seed: int, empty_rate: float) -> None:
        dups = lost = 0
        for trial in range(25):
            rng = random.Random(seed * 1000 + trial)
            n = rng.randint(0, 3000)
            rows = [f"n{i}" for i in range(n)]
            share = rng.choice([0.0005, 0.003, 0.03, 0.3])
            match = {r for r in rows if rng.random() < share}
            got = await _walk(rows, match, empty_rate, seed * 31 + trial, anchored=True)
            dups += len(got) != len(set(got))
            lost += bool(match - set(got))
        assert (dups, lost) == (0, 0)

    async def test_without_the_anchor_the_same_walks_repeat_rows(self) -> None:
        """Control: the empty resume page repeats rows when nothing carries the anchor over it."""
        dups = 0
        for trial in range(60):
            rng = random.Random(trial)
            rows = [f"n{i}" for i in range(rng.randint(500, 3000))]
            match = {r for r in rows if rng.random() < 0.3}
            got = await _walk(rows, match, 0.5, trial, anchored=False)
            dups += len(got) != len(set(got))
        assert dups > 0

    async def test_an_empty_last_batch_leaves_the_positions_of_the_rows_read_with_their_anchors(self) -> None:
        source = _Scripted([f"n{i}" for i in range(5000)], 0.0, random.Random(0))
        calls = {"n": 0}
        real = source.fetch

        async def fetch(at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
            calls["n"] += 1
            if calls["n"] >= 2:     # every read after the first is the empty scan-budget page, the last one included
                return KnowledgeHubNodesResponse(
                    success=True, items=[],
                    pagination=PaginationInfo(limit=BATCH, totalItems=5000, hasNext=True, hasPrev=False, nextCursor=at.cursor or "0"),
                )
            return await real(at, first=first)

        async def inside(ids: list[str]) -> set[str]:
            return {i for i in ids if i == "n5"}

        read = await read_inside(fetch, inside, start=Position(anchor="n3"), want=5, anchored=True)
        assert [i.id for i in read.kept] == ["n5"] and calls["n"] == 6
        # the row read is consumed: the stop after it holds no anchor, the position after it names the next unread row
        assert read.stop is not None and read.stop.anchor is None
        assert read.after[0] is not None and read.after[0].anchor == "n6"
        token = encode_bounded_cursor("search", 1, read.after[0], {"listing_ext": "1"})
        assert decode_bounded_cursor(token).position == read.after[0]

    async def test_an_empty_resume_page_keeps_the_anchor_in_the_next_position(self) -> None:
        async def fetch(at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
            return KnowledgeHubNodesResponse(
                success=True, items=[],
                pagination=PaginationInfo(limit=BATCH, totalItems=9, hasNext=True, hasPrev=False, nextCursor=at.cursor or "x"),
            )

        async def inside(ids: list[str]) -> set[str]:
            return set(ids)

        read = await read_inside(fetch, inside, start=Position("x", 2, 0, anchor="n7"), want=5, anchored=True)
        assert read.stop is not None and read.stop.anchor == "n7" and read.kept == []
        token = encode_bounded_cursor("search", 0, read.stop, {"listing_ext": "1"})
        assert decode_bounded_cursor(token).position.anchor == "n7"

    async def test_a_non_empty_batch_without_the_anchor_is_kept_whole(self) -> None:
        source = _Scripted([f"n{i}" for i in range(50)], 0.0, random.Random(0))

        async def inside(ids: list[str]) -> set[str]:
            return set(ids)

        read = await read_inside(source.fetch, inside, start=Position(anchor="gone"), want=500, anchored=True)
        assert len(read.kept) == 50

    async def test_a_row_is_kept_once_per_request(self) -> None:
        async def fetch(at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
            ids = ["a", "b", "b", "c"]
            return KnowledgeHubNodesResponse(
                success=True,
                items=[NodeItem(id=i, name=i, nodeType=NodeType.RECORD, origin=OriginType.COLLECTION, createdAt=1, updatedAt=1,
                                hasChildren=False) for i in ids],
                pagination=PaginationInfo(limit=4, totalItems=4, hasNext=False, hasPrev=False),
            )

        async def inside(ids: list[str]) -> set[str]:
            return set(ids)

        read = await read_inside(fetch, inside, start=Position(), want=10, anchored=True)
        assert [i.id for i in read.kept] == ["a", "b", "c"]

    async def test_a_row_removed_before_the_skip_point_is_not_lost(self) -> None:
        """A keyset source (its cursor names the last row read) loses a row between two requests: the first unread row moves
        back past the skip point, and the anchor is looked for in the whole batch."""
        lost_with, lost_without = 0, 0
        for anchored in (True, False):
            for trial in range(60):
                rng = random.Random(55100 + trial)
                rows = ["n%05d" % i for i in range(rng.randint(200, 3000))]
                match = {r for r in rows if rng.random() < 0.3}
                got, gone = await _walk_keyset(rows, match, trial, anchored=anchored)
                lost = bool(match - set(got) - gone)
                if anchored:
                    lost_with += lost
                else:
                    lost_without += lost
        assert lost_with == 0
        assert lost_without > 0          # control: without the anchor the same walks lose rows

    async def test_a_row_before_the_skip_point_and_the_anchor_row_both_removed_lose_no_row(self) -> None:
        lost = 0
        for trial in range(60):
            rng = random.Random(77100 + trial)
            rows = ["n%05d" % i for i in range(rng.randint(200, 3000))]
            match = {r for r in rows if rng.random() < 0.3}
            got, gone = await _walk_keyset(rows, match, trial, anchored=True, remove="both")
            lost += bool(match - set(got) - gone)
        assert lost == 0

    @staticmethod
    async def _resume(items: list[str], position: Position) -> list[str]:
        async def fetch(at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
            return KnowledgeHubNodesResponse(
                success=True,
                items=[NodeItem(id=i, name=i, nodeType=NodeType.RECORD, origin=OriginType.COLLECTION, createdAt=1, updatedAt=1,
                                hasChildren=False) for i in items],
                pagination=PaginationInfo(limit=BATCH, totalItems=len(items), hasNext=False, hasPrev=False),
            )

        async def inside(ids: list[str]) -> set[str]:
            return set(ids)

        return [i.id for i in (await read_inside(fetch, inside, start=position, want=50, anchored=True)).kept]

    async def test_a_batch_without_the_anchor_is_kept_whole_from_its_first_row(self) -> None:
        # [A..F] read up to skip 3, the first unread row D; A and D are removed before the next read: E must come back.
        assert await self._resume(["B", "C", "E", "F"], Position(skip=3, anchor="D")) == ["B", "C", "E", "F"]

    async def test_a_batch_shorter_than_the_skip_point_is_kept_whole(self) -> None:
        assert await self._resume(["B", "C"], Position(skip=5, anchor="D")) == ["B", "C"]

    async def test_a_page_of_two_loses_no_row_when_the_first_and_the_anchor_row_are_removed(self) -> None:
        rows = ["a", "b", "c", "d"]
        source_rows = list(rows)

        async def fetch(at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
            return KnowledgeHubNodesResponse(
                success=True,
                items=[NodeItem(id=i, name=i, nodeType=NodeType.RECORD, origin=OriginType.COLLECTION, createdAt=1, updatedAt=1,
                                hasChildren=False) for i in source_rows],
                pagination=PaginationInfo(limit=BATCH, totalItems=4, hasNext=False, hasPrev=False),
            )

        async def inside(ids: list[str]) -> set[str]:
            return set(ids)

        first = await read_inside(fetch, inside, start=Position(), want=3, anchored=True)
        assert [i.id for i in first.kept[:2]] == ["a", "b"]
        position = first.after[1]
        assert position.anchor == "c"
        source_rows.remove("a")
        source_rows.remove("c")
        second = await read_inside(fetch, inside, start=position, want=3, anchored=True)
        assert "d" in [i.id for i in second.kept]

    def test_an_anchor_is_written_and_read_only_with_an_extension(self) -> None:
        with_ext = encode_bounded_cursor("search", 1, Position("c", 2, 3, anchor="n9"), {"listing_ext": "1"})
        assert decode_bounded_cursor(with_ext).position.anchor == "n9"
        without = encode_bounded_cursor("search", 1, Position("c", 2, 3, anchor="n9"), {"q": "ab"})
        assert decode_bounded_cursor(without).position.anchor is None
        assert kh_bounded.is_bounded_cursor(with_ext)


class TestCountsCoverTheWholeAnswer:
    """``counts`` of a page whose one read covered the whole answer count every row that read kept, as they always did, not the page's rows."""

    async def test_the_refill_counts_what_it_read_not_the_page(self) -> None:
        with _with_listing(Listing(lambda item: True)):
            page = await _call(Source(10), request=_request({"k": "1"}), include="counts", limit=3)
        assert page.pagination.totalItems == 10
        assert page.counts is not None and page.counts.total == 10

    async def test_the_connection_limited_search_counts_what_it_read_not_the_page(self) -> None:
        source = Source(10)
        request = MagicMock()
        request.state.user = {"userId": "u1", "orgId": "o1"}
        query = {**BASE_ARGS, "limit": 3, "include": ["counts"], "q": "x", "org_id": "o1", "user_id": "u1"}
        with patch.object(knowledge_hub_router, "ids_outside_connection", AsyncMock(return_value=set())):
            page = await knowledge_hub_router._search_inside_connection(
                request, source, query, frozenset({"a"}), seen=0, position=Position(), by_cursor=False, params={},
            )
        assert page.counts is not None and page.counts.total == page.pagination.totalItems == 10
