"""Listing issues or merge requests by update time without losing any to concurrent edits.

GitLab's ``page=N`` is an offset. In an ``updated_at asc`` listing an item edited between
two page requests moves to the end, and one deleted disappears; either way every later
item moves up a place and the one that crosses the page boundary is never read. The
checkpoint then moves past it, so it is not read again until it changes.

Here every request asks again from the last update time already read, so a move or a
removal cannot shift anything past the reader. GitLab's ``updated_after`` is inclusive,
so the items at that exact time come back and are dropped by id.

The end date of the Modified filter is not sent to GitLab. An item changed after it has
left the filter, and only a search without an upper bound shows that: by the same change
people may have lost it. Such an item comes back as a ``LeftWindow``, for the caller to remove.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import TYPE_CHECKING, Any, NamedTuple

from app.sources.client.gitlab.gitlab import GitLabResponse

if TYPE_CHECKING:
    from collections.abc import Callable

    from .runtime import RuntimeHelper

_PAGE_SIZE = 100
# GitLab returns update times to the millisecond; the stored value can be finer.
_ONE_MS = timedelta(milliseconds=1)


def _updated(item: object) -> datetime:
    """At GitLab's millisecond precision (``parse_timestamp`` keeps whole seconds)."""
    value = datetime.fromisoformat(str(item.updated_at).replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class LeftWindow(NamedTuple):
    """An item changed after the end date of the Modified filter: what its removal needs, not its text, as a project
    can hold very many of them."""

    id: int
    iid: int
    updated_at: str


class UpdateOrderedListing:
    """Reads every item updated since ``updated_after``, oldest change first."""

    def __init__(self, runtime: "RuntimeHelper", page_size: int = _PAGE_SIZE) -> None:
        self.runtime = runtime
        self.page_size = page_size

    async def list(
        self,
        method: Callable[..., GitLabResponse],
        *,
        project_id: int,
        updated_after: datetime | None,
        window_end: datetime | None,
        created_after: datetime | None,
        created_before: datetime | None,
    ) -> GitLabResponse:
        """``success=False`` with what was read so far when a page fails. An item changed after ``window_end`` is a
        ``LeftWindow``."""
        by_id: dict[int, Any] = {}
        cursor = updated_after

        def take(items: list[Any]) -> None:
            for item in items:
                left = window_end is not None and _updated(item) > window_end
                by_id[item.id] = LeftWindow(item.id, item.iid, item.updated_at) if left else item

        async def page(after: datetime | None, before: datetime | None, number: int) -> tuple[GitLabResponse, bool]:
            """One page, and whether GitLab says another follows (``x-next-page``): the
            server may cap a page below the size asked for."""
            # The first page is what GitLab returns unasked. Naming it beside ``iterator=True``
            # makes python-gitlab warn on every request, so only a later page is named.
            offset: dict[str, int] = {"page": number} if number > 1 else {}
            res = await self.runtime.ds_call(
                method,
                project_id=project_id,
                updated_after=after,
                updated_before=before,
                created_after=created_after,
                created_before=created_before,
                order_by="updated_at",
                sort="asc",
                per_page=self.page_size,
                iterator=True,
                **offset,
            )
            if not res.success or res.data is None:
                return res, False
            gl_list = res.data
            # Only the page already fetched: islice stops before the list asks for the next one.
            items = list(islice(gl_list, gl_list.per_page or self.page_size))
            return GitLabResponse(success=True, data=items), gl_list.next_page is not None

        def failed(res: GitLabResponse) -> GitLabResponse:
            return GitLabResponse(success=False, data=list(by_id.values()), error=res.error,
                                  status_code=res.status_code)

        while True:
            res, more = await page(cursor, None, 1)
            if not res.success:
                return failed(res)
            items = list(res.data or [])
            take(items)
            if not more or not items:
                break
            last = _updated(items[-1])
            if cursor is None or last > cursor:
                cursor = last
                continue
            # A whole page changed in the same millisecond: read that millisecond by
            # offset (it cannot move: anything edited now leaves it), then step past it.
            instant_end = last + _ONE_MS - timedelta(microseconds=1)
            number = 2
            while more:
                res, more = await page(last, instant_end, number)
                if not res.success:
                    return failed(res)
                take(res.data or [])
                number += 1
            cursor = last + _ONE_MS
        ordered = sorted(by_id.values(), key=lambda i: (_updated(i), i.id))
        return GitLabResponse(success=True, data=ordered)


class WholePages:
    """A page-numbered listing read to its end in one call, as ``get_all=True`` reads it, that fails when GitLab
    answers a page after the first with no rows: such a page carries no next link either, so the read would look whole
    while every row after it is missing. Named as the listing it reads, so retries, logs and tests see that listing."""

    def __init__(self, method: Callable[..., GitLabResponse]) -> None:
        self.method = method
        self.__name__ = getattr(method, "__name__", "listing")

    def __repr__(self) -> str:
        return f"<whole pages of {self.method!r}>"

    def __call__(self, *args: Any, **kwargs: Any) -> GitLabResponse:  # noqa: ANN401
        res = self.method(*args, iterator=True, **kwargs)
        if not res.success or isinstance(res.data, list):
            return res
        pages = res.data
        rows: list[Any] = []
        last_with_rows: int | None = None
        try:
            for row in pages:
                rows.append(row)
                last_with_rows = _page_number(pages)
            last = _page_number(pages)
        except Exception as e:
            code = getattr(e, "response_code", None)
            return GitLabResponse(success=False, data=rows, error=str(e),
                                  status_code=code if isinstance(code, int) else None)
        # No rows at all is a single empty page, which callers already take as unknown.
        if rows and (last is None or last != last_with_rows):
            return GitLabResponse(
                success=False, data=rows,
                error="GitLab did not number the pages" if last is None else f"page {last} came back empty",
            )
        return GitLabResponse(success=True, data=rows)


def _page_number(pages: Any) -> int | None:  # noqa: ANN401
    """The number of the page read last (GitLab's ``X-Page``); None when GitLab did not send one."""
    try:
        return int(pages.current_page)
    except (AssertionError, TypeError, ValueError):
        return None
