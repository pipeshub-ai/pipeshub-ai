"""Short handles for the paging cursors ``navigate`` and ``list_files`` print.

A knowledge hub cursor is signed and carries its listing's filters, about a thousand characters. A model that copies one
gets a character wrong, the signature does not verify, and the rest of the list cannot be read. So the tools print a
handle instead (``after29-7f3a2c``: go on after row 29) and keep the cursor it stands for in the run's tool state, as
``RecordIdShortener`` keeps short record ids. What a handle opens is the cursor, with every check of its own: whom it was
issued to, and for which place, sources and dates.

The state ends with the run; the text stays in the conversation. For a handle this run did not print, ``reopen`` reads
the same listing again, as the person may read it now, up to the row the handle names, and goes on from there only when
it is still the row the handle was printed for. The six characters are a digest of the person, the organization, the
conversation, the listing with its filters, and that row, so a handle of anyone or anything else is refused. They only
tell handles apart: what may be read is decided by the listing, on every page.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.connectors.sources.localKB.handlers.knowledge_hub_service import MAX_PAGE_WALK
from app.modules.retrieval.turn_filters import token_user_id_of
from app.utils.record_access import knowledge_user_id_of
from harness_core.contracts.canonical_json import canonical_sha256

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

PAGE_HANDLES_KEY = "_kg_page_handles"

_HANDLE = re.compile(r"(?:after(\d+)|next)-[0-9a-f]{6}")
# Rows read at a time to reach a row by its number: the most a listing reads at once.
_REREAD_ROWS = 200


@dataclass
class _Pages:
    """What a run knows of one listing."""

    opens: dict[int, str] = field(default_factory=dict)  # page number -> the handle that opens it
    end: int | None = None  # the number of the page the list ended with
    cut: bool = False  # a page showed fewer rows than it read, so page numbers no longer count in limits


@dataclass
class _Run:
    cursors: dict[str, str] = field(default_factory=dict)  # handle -> the cursor it stands for
    listings: dict[str, _Pages] = field(default_factory=dict)


def is_page_handle(cursor: str | None) -> bool:
    return bool(cursor and _HANDLE.fullmatch(cursor.strip()))


def call_text(tool: str, **arguments: object) -> str:
    """The call of ``tool`` with these arguments, as the model writes it; one that is not set is left out."""
    given = ", ".join(f"{name}={json.dumps(value, ensure_ascii=False)}" for name, value in arguments.items() if value)
    return f"{tool}({given})"


def cannot_go_on(handle: str, first_page_call: str) -> str:
    """Said for a handle that opens nothing (``ListingPages.reopen``): the list is read again, not answered from in part."""
    return (
        f'This list cannot go on from cursor="{handle}": the list has changed since that cursor was printed, or it is not a '
        "cursor of this list in this conversation. The rows you have are not the whole list, so do not answer from them. "
        f"Start the list again now, with any filter it had: {first_page_call}"
    )


class ListingPages:
    """The pages of one listing in one run. ``question`` is everything that decides which rows it has."""

    def __init__(self, state: dict[str, Any], org_id: str, tool: str, question: Sequence[object]) -> None:
        self._run: _Run = state.setdefault(PAGE_HANDLES_KEY, _Run())
        self._conversation = state.get("conversation_id")
        self._listing = canonical_sha256([
            org_id, token_user_id_of(state), knowledge_user_id_of(state), self._conversation, tool, *question,
        ])
        self._pages = self._run.listings.setdefault(self._listing, _Pages())

    def handle(self, place: int | None, row_id: str | None, came_by: str | None = None) -> str:
        """The handle that goes on after ``row_id``, row number ``place`` of the listing (None: a place not to be shown).

        The same page prints the same handle each time, so a repeated result still reads as repeated. A page without a
        row to go on after is told from the one before it by the cursor that led to it, ``came_by``."""
        tag = canonical_sha256([self._listing, place, row_id, None if row_id else came_by])[:6]
        return f"after{place}-{tag}" if place else f"next-{tag}"

    def keep(self, handle: str | None, cursor: str | None, *, page: int | None, cut: bool) -> None:
        """Remember what a page printed for the rest of the list: a handle and the cursor it stands for, or neither when
        the list ended with it. ``page``: the page's number, None when it has none."""
        if handle and cursor:
            self._run.cursors[handle] = cursor
        self._pages.cut = self._pages.cut or cut
        if page is not None:
            # A page shown again may end at another row, and the pages known after it began where it ended before.
            self._pages.opens = {n: h for n, h in self._pages.opens.items() if n <= page} | ({page + 1: handle} if handle else {})
            self._pages.end = None if handle else page

    def resume(self, cursor: str | None, page: int) -> tuple[str | None, str | None, int | None]:
        """The page a call asks for, by ``cursor`` or else by number: its handle, the cursor to read it with and its
        number, each None where there is none. A handle without a cursor is one this run did not print (``reopen``).

        A page asked for by number starts after the last row the page before it showed, which may be fewer than its
        limit."""
        if cursor and not is_page_handle(cursor):
            return None, cursor, None
        if cursor:
            handle = cursor.strip()
            page = next((number for number, opened_by in self._pages.opens.items() if opened_by == handle), 0)
        else:
            handle = self._pages.opens.get(page)
        return handle, self._run.cursors.get(handle) if handle else None, page or None

    def cannot_count_to(self, page: int) -> bool:
        """Whether nobody can say where page ``page`` starts: a page before it showed fewer rows than its limit. Past the
        page the list ended with, its number says enough: there is nothing on it."""
        if page <= 1 or page in self._pages.opens or (self._pages.end and page > self._pages.end):
            return False
        return self._pages.cut

    @property
    def last(self) -> str | None:
        """The handle of the furthest page known."""
        return self._pages.opens[max(self._pages.opens)] if self._pages.opens else None

    async def reopen(
        self, handle: str, read: Callable[[int, int], Awaitable[tuple[Sequence[str], Callable[[str], str | None] | None]]],
    ) -> str | None:
        """The cursor that goes on from a handle printed for an earlier question or by another process; None when it is
        not a handle of this listing or the listing has changed there. ``read(page, rows)`` reads a page of the listing
        and gives its row ids and what gives the cursor after one."""
        found = _HANDLE.fullmatch(handle)
        place = int(found[1] or 0) if found else 0
        page, index = divmod(place - 1, _REREAD_ROWS)
        if not place or not self._conversation or page >= MAX_PAGE_WALK:
            return None
        row_ids, cursor_after = await read(page + 1, _REREAD_ROWS)
        if index >= len(row_ids) or cursor_after is None or self.handle(place, row_ids[index]) != handle:
            return None
        return cursor_after(row_ids[index])


__all__ = ["PAGE_HANDLES_KEY", "ListingPages", "call_text", "cannot_go_on", "is_page_handle"]
