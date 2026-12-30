"""Unit tests for UpdateOrderedListing: issues and merge requests read by update time."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from app.connectors.sources.gitlab.listing import (
    LeftWindow,
    UpdateOrderedListing,
    WholePages,
)
from app.sources.client.gitlab.gitlab import GitLabResponse


def _item(item_id: int, updated: str) -> SimpleNamespace:
    return SimpleNamespace(id=item_id, iid=item_id + 500, updated_at=updated)


def _iso(ms: int) -> str:
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


class _Page(list):
    """What python-gitlab hands back for ``iterator=True``: the page, and its paging headers."""

    def __init__(self, items: list, per_page: int, next_page: int | None) -> None:
        super().__init__(items)
        self.per_page = per_page
        self.next_page = next_page


def _server(items: list[SimpleNamespace], cap: int, calls: list[dict]) -> AsyncMock:
    """Answers like GitLab: ``updated_after``/``updated_before`` inclusive, ascending, offset pages."""

    def parse(v: datetime | None) -> float | None:
        return v.timestamp() if v else None

    async def ds_call(method, **kw) -> object:
        calls.append(kw)
        after, before = parse(kw.get("updated_after")), parse(kw.get("updated_before"))

        def t(i) -> float:
            return datetime.fromisoformat(i.updated_at.replace("Z", "+00:00")).timestamp()

        rows = sorted((i for i in items if (after is None or t(i) >= after - 1e-9)
                       and (before is None or t(i) <= before + 1e-9)), key=lambda i: (t(i), i.id))
        size = min(kw["per_page"], cap)
        page = kw.get("page", 1)  # GitLab answers with the first page when none is named
        chunk = rows[(page - 1) * size: page * size]
        more = page * size < len(rows)
        return GitLabResponse(success=True, data=_Page(chunk, size, page + 1 if more else None))

    return AsyncMock(side_effect=ds_call)


def _listing(ds_call: AsyncMock, page_size: int = 3) -> UpdateOrderedListing:
    runtime = MagicMock()
    runtime.ds_call = ds_call
    return UpdateOrderedListing(runtime, page_size=page_size)


async def _run(listing: UpdateOrderedListing, window_end: datetime | None = None) -> GitLabResponse:
    return await listing.list(MagicMock(), project_id=1, updated_after=None, window_end=window_end,
                              created_after=None, created_before=None)


async def test_reads_every_item_in_update_order() -> None:
    items = [_item(n, _iso(1_000_000 + n * 10)) for n in range(1, 11)]
    calls: list[dict] = []
    res = await _run(_listing(_server(items, 100, calls)))
    assert res.success
    assert [i.id for i in res.data] == list(range(1, 11))
    assert len(calls) > 1
    assert all(c["iterator"] is True for c in calls)
    # No page is named: that is the first page, so a moving list is never read by offset, and
    # python-gitlab does not warn that `page=1` was given beside `iterator=True`.
    assert all("page" not in c for c in calls)


async def test_a_page_capped_below_the_size_asked_is_not_the_end() -> None:
    items = [_item(n, _iso(1_000_000 + n * 10)) for n in range(1, 11)]
    res = await _run(_listing(_server(items, 2, []), page_size=100))
    assert [i.id for i in res.data] == list(range(1, 11))


async def test_an_item_edited_between_pages_does_not_hide_another() -> None:
    items = [_item(n, _iso(1_000_000 + n * 10)) for n in range(1, 11)]
    calls: list[dict] = []
    inner = _server(items, 100, calls)

    async def ds_call(method, **kw) -> object:
        if len(calls) == 1:  # between the first and the second page
            items[0].updated_at = _iso(2_000_000)
        return await inner(method, **kw)

    res = await _run(_listing(AsyncMock(side_effect=ds_call)))
    assert {i.id for i in res.data} == set(range(1, 11))


async def test_a_whole_page_in_one_millisecond() -> None:
    items = [_item(n, _iso(1_000_000)) for n in range(1, 8)] + [_item(99, _iso(1_000_500))]
    calls: list[dict] = []
    res = await _run(_listing(_server(items, 100, calls), page_size=3))
    assert {i.id for i in res.data} == {*range(1, 8), 99}
    # Only that millisecond is read by offset, and its later pages are still asked for by number.
    assert [c["page"] for c in calls if "page" in c] == [2, 3]


async def test_what_changed_after_the_end_of_the_window_comes_without_its_text() -> None:
    items = [_item(n, _iso(1_000_000 + n * 10)) for n in range(1, 11)]
    calls: list[dict] = []
    res = await _run(_listing(_server(items, 100, calls)), datetime.fromtimestamp(1_000.060, tz=timezone.utc))
    assert res.data[:6] == items[:6]        # the end itself is inside
    assert res.data[6:] == [LeftWindow(n, n + 500, _iso(1_000_000 + n * 10)) for n in range(7, 11)]
    assert not any(c["updated_before"] for c in calls)      # GitLab is never asked to leave them out


async def test_an_item_that_leaves_the_window_while_it_is_listed_has_left() -> None:
    items = [_item(n, _iso(1_000_000 + n * 10)) for n in range(1, 8)]
    inner = _server(items, 100, [])

    async def ds_call(method, **kw) -> object:
        page = await inner(method, **kw)
        items[0].updated_at = _iso(1_000_900)      # edited once its page was read: it comes again at the end
        return page

    seen_first = _item(1, items[0].updated_at)
    res = await _run(_listing(AsyncMock(side_effect=ds_call)), datetime.fromtimestamp(1_000.500, tz=timezone.utc))
    assert [i.id for i in res.data] == [2, 3, 4, 5, 6, 7, 1]
    assert res.data[-1] == LeftWindow(1, 501, _iso(1_000_900)) and seen_first.updated_at == _iso(1_000_010)


async def test_a_failed_page_says_so_and_keeps_what_was_read() -> None:
    items = [_item(n, _iso(1_000_000 + n * 10)) for n in range(1, 11)]
    inner = _server(items, 100, [])
    seen = {"n": 0}

    async def ds_call(method, **kw) -> object:
        seen["n"] += 1
        if seen["n"] == 2:
            return GitLabResponse(success=False, error="502", status_code=502)
        return await inner(method, **kw)

    res = await _run(_listing(AsyncMock(side_effect=ds_call)))
    assert res.success is False
    assert res.status_code == 502
    assert [i.id for i in res.data] == [1, 2, 3]


class _Pages:
    """What python-gitlab hands back for ``iterator=True``: rows fetched a page at a time, numbered as GitLab's
    ``X-Page`` numbers them (None: no such header). An exception in place of a page is the failed request for it."""

    def __init__(self, pages: list[list | Exception], numbers: list[int | None] | None = None) -> None:
        self.pages = pages
        self.numbers = numbers or list(range(1, len(pages) + 1))
        self.at = 0

    @property
    def current_page(self) -> int:
        number = self.numbers[self.at]
        assert number is not None
        return number

    def __iter__(self):  # noqa: ANN204
        for i, page in enumerate(self.pages):
            self.at = i
            if isinstance(page, Exception):
                raise page
            yield from page


class _Refused(Exception):
    response_code = 403


def _whole(pages: object) -> GitLabResponse:
    def list_project_members_all(**kwargs: object) -> GitLabResponse:
        assert kwargs == {"project_id": 11, "iterator": True}
        return GitLabResponse(success=True, data=pages)

    return WholePages(list_project_members_all)(project_id=11)


class TestWholePages:
    def test_every_page_with_rows_is_a_whole_read(self) -> None:
        res = _whole(_Pages([[1, 2], [3]]))
        assert (res.success, res.data) == (True, [1, 2, 3])

    def test_a_page_after_the_first_that_comes_back_empty_is_a_cut(self) -> None:
        # GitLab gives such a page no next link: without this the walk would end there and look whole.
        res = _whole(_Pages([[1, 2], []]))
        assert (res.success, res.data) == (False, [1, 2])
        assert res.error == "page 2 came back empty"

    def test_pages_gitlab_did_not_number_are_a_cut(self) -> None:
        res = _whole(_Pages([[1, 2], [3]], numbers=[1, None]))
        assert not res.success

    def test_no_rows_at_all_is_an_empty_read(self) -> None:
        # Callers take an empty member list as unknown, not as nobody.
        res = _whole(_Pages([[]], numbers=[None]))
        assert (res.success, res.data) == (True, [])

    def test_a_page_that_fails_is_a_failed_read_with_its_status(self) -> None:
        res = _whole(_Pages([[1, 2], _Refused("403 Forbidden")]))
        assert (res.success, res.data, res.status_code) == (False, [1, 2], 403)

    def test_a_failed_first_read_and_a_whole_list_pass_through(self) -> None:
        failed = GitLabResponse(success=False, error="boom", status_code=503)
        assert WholePages(lambda **_: failed)() is failed
        whole = GitLabResponse(success=True, data=[1])
        assert WholePages(lambda **_: whole)() is whole

    def test_it_is_named_as_the_listing_it_reads(self) -> None:
        def list_group_members_all() -> None: ...

        wrapped = WholePages(list_group_members_all)
        assert wrapped.__name__ == "list_group_members_all"
        assert "list_group_members_all" in repr(wrapped)
