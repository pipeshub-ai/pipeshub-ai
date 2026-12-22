"""A connector that stops looking before it has a page (a bound on its scan) says where it got to, and the listing goes on from there: no row is dropped or listed twice, and a page with no rows
still has a cursor. A provider that never says so (Neo4j, ArangoDB) gives the pages it always did."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.localKB.handlers import knowledge_hub_service as khs
from app.connectors.sources.localKB.handlers.kh_merge import key_for
from app.connectors.sources.localKB.handlers.kh_search import SearchPage
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.exceptions.graph_db_exceptions import KnowledgeHubListingNotReady
from app.services.graph_db.interface.graph_db_provider import KH_SKIP_READS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

from .test_kh_search import (
    ORG,
    SECRET,
    USER_ID,
    USER_KEY,
    FakeProvider,
    row,
    search_page,
)


class StallingProvider(FakeProvider):
    """Looks at ``reach`` candidates per call and keeps those in ``readable``; at the bound it says where it got to."""

    def __init__(self, rows_by_connector: dict[str, list[dict]], readable: dict[str, set[str]], reach: int) -> None:
        super().__init__(rows_by_connector)
        self.readable, self.reach = readable, reach

    async def get_knowledge_hub_connector_page_v3(self, *, app_id, **kwargs) -> dict:
        self.calls.append({"app_id": app_id, **kwargs})
        rows = sorted(self.rows_by_connector[app_id], key=lambda r: key_for(r, descending=False))
        after = kwargs.get("after")
        if after is not None:
            edge = key_for(after, descending=False)
            rows = [r for r in rows if key_for(r, descending=False) > edge]
        seen, found = rows[:self.reach], []
        found = [r for r in seen if r["id"] in self.readable.get(app_id, set())][:kwargs["limit"] + 1]
        out = {"rows": found[:kwargs["limit"]], "hasMore": len(found) > kwargs["limit"], "total": None, "counts": None, "scope": None}
        if len(rows) > len(seen) and len(found) <= kwargs["limit"]:
            last = seen[-1]
            out["hasMore"], out["resume"] = True, {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        return out


def _walk(provider: StallingProvider, limit: int) -> tuple[list[str], list[int]]:
    ids, sizes, token = [], [], None
    for _ in range(200):
        page = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=limit, cursor_token=token, filters=None))
        ids += [r["id"] for r in page.rows]
        sizes.append(len(page.rows))
        token = page.next_cursor
        if not token:
            return ids, sizes
    raise AssertionError("did not end")


def test_every_readable_row_is_listed_once_when_connectors_stop_scanning_early() -> None:
    c1 = [row(f"a{i:02d}", f"a{i:02d}") for i in range(30)]
    c2 = [row(f"b{i:02d}", f"b{i:02d}") for i in range(30)]
    readable = {"c1": {r["id"] for r in c1 if int(r["id"][1:]) % 7 == 0}, "c2": {r["id"] for r in c2 if int(r["id"][1:]) >= 25}}
    ids, sizes = _walk(StallingProvider({"c1": c1, "c2": c2}, readable, reach=4), limit=3)
    assert sorted(ids) == sorted(readable["c1"] | readable["c2"]) and len(ids) == len(set(ids))
    assert 0 in sizes, "the walk was meant to meet a page with no rows"


def test_a_page_with_no_rows_and_more_to_scan_has_a_cursor() -> None:
    c1 = [row(f"a{i:02d}", f"a{i:02d}") for i in range(20)]
    provider = StallingProvider({"c1": c1}, {"c1": {"a19"}}, reach=5)
    page = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=3))
    assert page.rows == [] and page.next_cursor


def test_a_provider_that_never_stops_early_gives_the_pages_it_always_did() -> None:
    rows = [row(f"r{i:02d}", f"n{i:02d}") for i in range(10)]
    ids, sizes = _walk(FakeProvider({"c1": rows}), limit=4)
    assert ids == [r["id"] for r in rows] and sizes == [4, 4, 2]


class NotReadyProvider(FakeProvider):
    def __init__(self, rows_by_connector: dict[str, list[dict]], not_ready: set[str]) -> None:
        super().__init__(rows_by_connector)
        self.not_ready = not_ready

    async def get_knowledge_hub_connector_page_v3(self, *, app_id, **kwargs) -> dict:
        if app_id in self.not_ready:
            raise KnowledgeHubListingNotReady
        return await super().get_knowledge_hub_connector_page_v3(app_id=app_id, **kwargs)


def test_a_connector_not_ready_is_left_out_and_named_on_every_page_the_others_are_listed_on() -> None:
    c1 = [row(f"a{i:02d}", f"a{i:02d}") for i in range(9)]
    provider = NotReadyProvider({"c1": c1, "c2": [row("b00", "b00")]}, {"c2"})
    ids, notices, token = [], [], None
    for _ in range(20):
        page = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4, cursor_token=token))
        ids += [r["id"] for r in page.rows]
        notices.append(page.not_ready)
        token = page.next_cursor
        if not token:
            break
    assert ids == [r["id"] for r in c1] and len(notices) == 3 and all(n == ["c2"] for n in notices)


def test_a_connector_that_becomes_ready_mid_listing_stays_out_of_it_and_a_new_listing_takes_it_in() -> None:
    """c2 is not ready on the first page and ready from the second on; its rows lie on both sides of the first page's boundary. The listing it was left out of goes on without
    it, both ways, with the total it began with; a listing begun afterwards has it."""
    c1 = [row(f"a{i:02d}", f"n{2 * i:02d}") for i in range(9)]
    c2 = [row(f"b{i:02d}", f"n{2 * i + 1:02d}") for i in range(9)]
    provider = NotReadyProvider({"c1": c1, "c2": c2}, {"c2"})

    def page_at(token: str | None) -> SearchPage:
        return asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4, cursor_token=token))
    first = page_at(None)
    provider.not_ready = set()
    ids, pages, token = [r["id"] for r in first.rows], [first], first.next_cursor
    while token:
        page = page_at(token)
        ids, token = ids + [r["id"] for r in page.rows], page.next_cursor
        pages.append(page)
    assert ids == [r["id"] for r in c1]
    assert all(p.not_ready == ["c2"] and p.total == 9 for p in pages)
    back = page_at(pages[1].prev_cursor)
    assert [r["id"] for r in back.rows] == [r["id"] for r in c1[:4]] and back.not_ready == ["c2"]
    fresh = page_at(None)
    assert fresh.total == 18 and fresh.not_ready == [] and [r["id"] for r in fresh.rows] == ["a00", "b00", "a01", "b01"]


@pytest.mark.parametrize("way", ["next", "prev"])
def test_a_connector_that_stops_being_ready_mid_listing_restarts_it_counted_afresh(way: str) -> None:
    """c2 is counted and listed from page 1 on and stops being ready before the next request, either way. The listing it was counted in refuses its cursor (a 400: start
    again) instead of going on with a total that counts rows it can no longer list; the listing begun again names c2 and counts c1 alone."""
    from app.utils.kh_cursor import CursorError
    c1 = [row(f"a{i:02d}", f"n{2 * i:02d}") for i in range(9)]
    c2 = [row(f"b{i:02d}", f"n{2 * i + 1:02d}") for i in range(9)]
    provider = NotReadyProvider({"c1": c1, "c2": c2}, set())

    def page_at(token: str | None) -> SearchPage:
        return asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4, cursor_token=token))
    first = page_at(None)
    second = page_at(first.next_cursor)
    assert first.total == 18 and [r["id"] for r in second.rows] == ["a02", "b02", "a03", "b03"]
    provider.not_ready = {"c2"}
    with pytest.raises(CursorError):
        page_at(second.next_cursor if way == "next" else second.prev_cursor)
    again = page_at(None)
    assert again.total == 9 and again.not_ready == ["c2"] and [r["id"] for r in again.rows] == ["a00", "a01", "a02", "a03"]


@pytest.mark.parametrize("connectors", [["c1"], ["c1", "c2"]], ids=["only_one", "every_one"])
def test_a_walk_whose_every_queried_connector_stops_being_ready_is_restarted_not_retried(connectors: list[str]) -> None:
    """Every connector the next page asks stops being ready: the cursor is refused (a 400, start again), not answered as not ready (a 503 the caller
    retries with the same cursor and its stale total). A first page with nothing ready is still the not-ready answer."""
    from app.utils.kh_cursor import CursorError
    rows = {c: [row(f"{c}-{i:02d}", f"{c}{i:02d}") for i in range(9)] for c in connectors}
    provider = NotReadyProvider(rows, set())
    first = asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4))
    provider.not_ready = set(connectors)
    with pytest.raises(CursorError):
        asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4, cursor_token=first.next_cursor))
    with pytest.raises(KnowledgeHubListingNotReady):
        asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4))


def test_when_every_connector_is_not_ready_the_page_is_refused() -> None:
    provider = NotReadyProvider({"c1": [row("a", "a")], "c2": [row("b", "b")]}, {"c1", "c2"})
    with pytest.raises(KnowledgeHubListingNotReady):
        asyncio.run(search_page(provider, user_key=USER_KEY, user_id=USER_ID, org_id=ORG, secret=SECRET, limit=4))


def _svc(skip_rows: int = 1000) -> SimpleNamespace:
    """The service as ``_walk_pages`` reads it: its backend's read size for the rows before a numbered page."""
    return SimpleNamespace(graph_provider=SimpleNamespace(kh_skip_rows=skip_rows))


def _page(rows: list[dict], scan_cursor: str | None) -> SearchPage:
    return SearchPage(rows=rows, total=0, counts_by_type={}, start_index=0, end_index=0, next_cursor=scan_cursor or "end", prev_cursor=None, scan_cursor=scan_cursor)


def test_the_service_goes_on_from_empty_pages_within_its_budget_and_returns_the_empty_page_when_it_runs_out(monkeypatch) -> None:
    seen: list[str | None] = []

    async def fetch(token: str | None, rows: int) -> SearchPage:
        seen.append(token)
        return _page([row("r", "r")], None) if token == "c3" else _page([], f"c{len(seen) + 1}")
    got = asyncio.run(KnowledgeHubService._walk_pages(_svc(), fetch, None, 1, 1))      # type: ignore[arg-type]
    assert [r["id"] for r in got.rows] == ["r"] and seen == [None, "c2", "c3"]
    seen.clear()
    monkeypatch.setattr(khs, "SCAN_BUDGET_S", 0.0)
    got = asyncio.run(KnowledgeHubService._walk_pages(_svc(), fetch, None, 1, 1))      # type: ignore[arg-type]
    assert got.rows == [] and got.next_cursor and seen == [None]


@pytest.mark.parametrize("short", [[20, 30], [1, 1, 1, 7, 40], [99]])
def test_a_page_number_starts_after_exactly_the_rows_before_it_however_short_the_reads_that_skip_them(short) -> None:
    """A read that stopped early at a bound returns fewer rows than asked, with a cursor to go on from: the skip goes on until every row before the page is read."""
    listing = [row(f"r{i:03d}", f"r{i:03d}") for i in range(400)]
    caps = iter(short)

    async def fetch(token: str | None, rows: int) -> SearchPage:
        start = int(token or 0)
        got = listing[start:start + min(rows, next(caps, rows))]
        end = start + len(got)
        return SearchPage(rows=got, total=len(listing), counts_by_type={}, start_index=start + 1, end_index=end, next_cursor=str(end) if end < len(listing) else None,
                          prev_cursor=None)
    got = asyncio.run(KnowledgeHubService._walk_pages(_svc(), fetch, None, 3, 50))      # type: ignore[arg-type]
    assert [r["id"] for r in got.rows] == [f"r{i:03d}" for i in range(100, 150)]


def test_a_skip_whose_read_finds_no_row_in_its_budget_hands_back_where_it_got_to(monkeypatch) -> None:
    """A read before the page that finds no row before the scan budget runs out stops the skip: the empty page and its cursor are the answer, never a page from too early."""
    monkeypatch.setattr(khs, "SCAN_BUDGET_S", 0.0)
    seen: list[str | None] = []

    async def fetch(token: str | None, rows: int) -> SearchPage:
        seen.append(token)
        return _page([row("a", "a")], None) if token is None else _page([], "c9")
    got = asyncio.run(KnowledgeHubService._walk_pages(_svc(), fetch, None, 5, 1))      # type: ignore[arg-type]
    assert got.rows == [] and got.scan_cursor == "c9" and seen == [None, "end"]


def test_the_reads_before_a_numbered_page_share_one_request_scoped_slot_and_the_page_is_read_without_it() -> None:
    """A backend may decide its listing once for the reads before a page (``KH_SKIP_READS``); the page itself, and every other request, sees none."""
    listing = [row(f"r{i:03d}", f"r{i:03d}") for i in range(10)]
    slots: list[object] = []

    async def fetch(token: str | None, rows: int) -> SearchPage:
        slots.append(KH_SKIP_READS.get())
        start = int(token or 0)
        got = listing[start:start + rows]
        return SearchPage(rows=got, total=len(listing), counts_by_type={}, start_index=start + 1, end_index=start + len(got),
                          next_cursor=str(start + len(got)), prev_cursor=None)

    async def two_requests() -> None:
        await asyncio.gather(KnowledgeHubService._walk_pages(_svc(0), fetch, None, 4, 2),      # type: ignore[arg-type]
                             KnowledgeHubService._walk_pages(_svc(0), fetch, None, 4, 2))      # type: ignore[arg-type]
    asyncio.run(two_requests())
    assert KH_SKIP_READS.get() is None
    skips = [s for s in slots if s is not None]
    assert len(skips) == 6 and slots.count(None) == 2      # three reads before each page, then the page
    assert len({id(s) for s in skips}) == 2      # one slot per request


def _placing(listing: list[dict], caps: list[int] | None = None) -> tuple[Callable[..., Awaitable[SearchPage]], list[tuple[str | None, int, int]]]:
    """A fetch that passes over ``skip`` rows in the read of its page (``search_page``), each read stopping after ``caps`` rows when given (a bound)."""
    reads: list[tuple[str | None, int, int]] = []
    capped = iter(caps or [])

    async def fetch(token: str | None, rows: int, skip: int = 0) -> SearchPage:
        reads.append((token, rows, skip))
        start = int(token or 0)
        end = min(len(listing), start + min(skip + rows, next(capped, skip + rows)))
        placed = min(skip, end - start)
        got = listing[start + placed:end]
        return SearchPage(rows=got, total=len(listing), counts_by_type={}, start_index=start + placed + 1 if got else 0, end_index=start + placed + len(got),
                          next_cursor=str(end) if end < len(listing) else None, prev_cursor=None, skipped=placed,
                          placed_cursor=str(start + placed) if skip and placed == skip else None, scan_cursor=str(end) if not got and end < len(listing) else None)
    return fetch, reads


@pytest.mark.parametrize(("page", "caps", "reads"), [(3, None, 1), (1, None, 1), (3, [60], 2), (3, [30, 30, 100], 3), (25, None, 2), (3, [120], 2), (3, [100], 2)])
def test_a_numbered_page_is_placed_and_read_in_one_read_and_goes_on_where_a_bound_stopped_it(page, caps, reads) -> None:
    """Past the rows a large read takes (``kh_skip_rows``) the rows before are read as before; the rest are passed over in the read of the page. A read
    that stopped at a bound before it passed them all goes on from where it got to; one that stopped inside the page (or at its first row) reads the page
    alone from where it starts, so the page is as full as one read after the rows before it."""
    listing = [row(f"r{i:03d}", f"r{i:03d}") for i in range(2000)]
    fetch, seen = _placing(listing, caps)
    got = asyncio.run(KnowledgeHubService._walk_pages(_svc(), fetch, None, page, 50, placing=True))      # type: ignore[arg-type]
    assert [r["id"] for r in got.rows] == [f"r{i:03d}" for i in range((page - 1) * 50, page * 50)]
    assert len(seen) == reads


def test_a_numbered_page_placed_past_the_end_is_empty() -> None:
    fetch, seen = _placing([row(f"r{i:03d}", f"r{i:03d}") for i in range(120)])
    got = asyncio.run(KnowledgeHubService._walk_pages(_svc(), fetch, None, 4, 50, placing=True))      # type: ignore[arg-type]
    assert (got.rows, got.next_cursor, got.prev_cursor, got.start_index) == ([], None, None, 0) and len(seen) == 1


@pytest.mark.parametrize("direction", ["next", "prev"])
def test_a_page_with_no_rows_that_stopped_at_a_bound_has_a_cursor_both_ways(direction: str) -> None:
    """A scoped page whose scan stopped at its bound before it found a row: it goes on from where it got to, and back from there too (the page it came from), so a
    page with no rows never strands the reader in either direction."""
    import logging
    from unittest.mock import AsyncMock

    from app.utils.kh_cursor import Boundary, KnowledgeHubCursor, decode

    service = KnowledgeHubService(logger=logging.getLogger("t"), graph_provider=AsyncMock(), config_service=AsyncMock())
    came_from = KnowledgeHubCursor(boundary=Boundary.of(row("r010", "name010")), direction=direction, items_seen=7, total=20)
    resume = {"nullRank": 0, "sortKey": "name500", "id": "r500"}
    part = {"rows": [], "hasMore": True, "total": None, "ids": [], "resume": resume}
    page = service._page_from_partition(part, came_from, SECRET, filters={}, sort_field="name", sort_dir="ASC", parent_id="app1", parent_type="app",
                                        mode="flat", user_id=USER_ID, org_id=ORG, want_counts=False)
    assert page.rows == [] and page.next_cursor and page.prev_cursor, page
    for token, way in ((page.next_cursor, "next"), (page.prev_cursor, "prev")):
        got = decode(token, SECRET)
        assert got.direction == way and got.boundary.as_after() == resume, (way, got)
