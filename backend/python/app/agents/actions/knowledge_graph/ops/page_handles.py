"""Short handles for the paging cursors ``navigate`` and ``list_files`` print.

A knowledge hub cursor is signed and carries its listing's filters, about a thousand characters. A model that copies one
gets a character wrong, the signature does not verify, and the rest of the list cannot be read. So the tools print a
handle instead (``after29-7f3a2c``: go on after row 29) and keep the cursor it stands for in the run's tool state, as
``RecordIdShortener`` keeps short record ids. What a handle opens is the cursor, with every check of its own: whom it was
issued to, and for which place, sources and dates.

A handle goes on with the list it was printed for, filters included. This run keeps that list with it, so a call that
leaves the filters out still gets that list, and so does the next page's handle; a call that names others is refused.

The state ends with the run; the text stays in the conversation. For a handle this run did not print, ``reopen`` reads
the listing the call names again, as the person may read it now, up to the row the handle names, and goes on from there
only when the rows up to it are still the ones the handle was printed for. The six characters are a digest of the
person, the organization, the conversation, the listing with its filters, and those rows, so a handle of anyone or
anything else is refused. That is why every printed call names the list's filters. The characters only tell handles
apart: what may be read is decided by the listing, on every page.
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

# ``after29-7f3a2c``. Where the reader is shown no row numbers, ``next-7f3a2c001d``: the same place, not to be read as a
# count. ``next-7f3a2c`` goes on from a page without a row, so nothing says where to find it again.
_HANDLE = re.compile(r"after(\d+)-[0-9a-f]{6}|next-[0-9a-f]{6}([0-9a-f]{4,})?")
# Rows read at a time to reach a row by its number: the most a listing reads at once.
_REREAD_ROWS = 200
# How a file listing is sorted when its call does not say. One that writes this out asks for no other list.
USUAL_SORT = {"sort_by": "updatedAt", "sort_order": "desc"}


@dataclass
class _Listing:
    """One list of a run: the call that asks for it and what is known of its pages."""

    tool: str
    key: str  # a digest of everything that decides its rows
    call: dict[str, Any]  # the call's arguments without its page, None where one is not given
    opens: dict[int, str] = field(default_factory=dict)  # page number -> the handle that opens it
    end: int | None = None  # the number of the page the list ended with
    cut: bool = False  # a page showed fewer rows than it read, so page numbers no longer count in limits


@dataclass(frozen=True)
class _Printed:
    """What a handle of this run stands for."""

    cursor: str
    listing: _Listing
    before: tuple[str, ...] | None  # the ids of the rows it goes on after, None where not all of them were read


@dataclass
class _Run:
    handles: dict[str, _Printed] = field(default_factory=dict)
    listings: dict[str, _Listing] = field(default_factory=dict)


def is_page_handle(cursor: str | None) -> bool:
    return bool(cursor and _HANDLE.fullmatch(cursor.strip()))


def _place_of(handle: str) -> int:
    """The number of the row a handle goes on after, 0 where it tells none."""
    found = _HANDLE.fullmatch(handle)
    return int(found[1] or 0) or int(found[2] or "0", 16) if found else 0


def arguments_text(**arguments: object) -> str:
    """These arguments as the model writes them in a call; one that is not given is left out."""
    return ", ".join(f"{name}={json.dumps(value, ensure_ascii=False)}" for name, value in arguments.items() if value)


def call_text(tool: str, **arguments: object) -> str:
    return f"{tool}({arguments_text(**arguments)})"


def start_again(tool: str, call: dict[str, Any]) -> str:
    """Said when a cursor opened nothing: the call that reads the list from its start. Nobody here can tell whether it
    left a filter out; the call that printed the cursor names them all, and the model has it."""
    return f"Start the list again now, with all filters of the call that printed that cursor: {call_text(tool, **call)}"


def cannot_go_on(handle: str, tool: str, call: dict[str, Any]) -> str:
    """Said for a handle that opens nothing (``ListingPages.reopen``): the list is read again, not answered from in part."""
    return (
        f'This list cannot go on from cursor="{handle}": the list has changed since that cursor was printed, it is not a '
        "cursor of this list in this conversation, or its place cannot be found again. The rows you have are not the whole "
        f"list, so do not answer from them. {start_again(tool, call)}"
    )


def _listing_of(state: dict[str, Any], tool: str, cursor: str | None, call: dict[str, Any]) -> _Listing | None:
    """The list a handle of this run goes on with; None for any other cursor and for a call that asks for another list.
    What the call leaves out is no difference: a cursor keeps its page's filters, as the tool's description says."""
    run: _Run | None = state.get(PAGE_HANDLES_KEY)
    printed = run.handles.get(cursor.strip()) if run and cursor else None
    if printed is None or printed.listing.tool != tool:
        return None
    its = printed.listing.call
    asked = {name: value for name, value in call.items() if value is not None and name != "limit"}
    if any(value != (its.get(name) or USUAL_SORT.get(name)) for name, value in asked.items()):
        return None
    return printed.listing


def whole_call(state: dict[str, Any], tool: str, cursor: str | None, call: dict[str, Any]) -> dict[str, Any]:
    """``call`` with what it leaves out of the list its handle goes on with, and without a usual sort it writes out."""
    listing = _listing_of(state, tool, cursor, call)
    its = listing.call if listing else {}
    given = {name: value for name, value in call.items() if value is not None and value != USUAL_SORT.get(name)}
    return dict.fromkeys(call) | its | given


class ListingPages:
    """The pages of the list a call reads: the one its handle was printed for in this run, or else the one its own
    arguments (``call``) ask for. ``question`` is everything that decides which rows that one has."""

    def __init__(
        self, state: dict[str, Any], org_id: str, tool: str, question: Sequence[object], call: dict[str, Any], cursor: str | None,
    ) -> None:
        self._run: _Run = state.setdefault(PAGE_HANDLES_KEY, _Run())
        self._conversation = state.get("conversation_id")
        self.call = whole_call(state, tool, cursor, call)
        self._listing = _listing_of(state, tool, cursor, call) or self._known(tool, [
            org_id, token_user_id_of(state), knowledge_user_id_of(state), self._conversation, tool, *question,
        ])
        # A full cursor carries filters of its own, which the call need not name: its pages are of a list only this run knows.
        full = cursor if cursor and not is_page_handle(cursor) else None
        self._shown = self._known(tool, [self._listing.key, full]) if full else self._listing
        # Of the page this call reads: the cursor it is read with, and the rows before it (``_Printed.before``).
        self._came_by: str | None = full
        self._before: tuple[str, ...] | None = None
        self._offered: dict[str, _Printed] = {}

    def _known(self, tool: str, question: Sequence[object]) -> _Listing:
        key = canonical_sha256(list(question))
        return self._run.listings.setdefault(key, _Listing(tool, key, self.call))

    def _tag(self, *names: object) -> str:
        return canonical_sha256([self._shown.key, *names])[:6]

    def _tag_of(self, rows: Sequence[str]) -> str:
        """The check characters of a handle that goes on after these rows, whatever order they stand in: a row that only
        moved among them was read."""
        return self._tag(len(rows), sorted(rows))

    def _tag_of_row(self, place: int, row_id: str) -> str:
        """Those of a handle from a page asked for by its number, before the pages in front of it were read."""
        return self._tag(place, row_id)

    def after(
        self, cursor: str | None, listed: Sequence[str], row_id: str | None, *, first: int | None, numbered: bool = True,
    ) -> str | None:
        """The handle for ``cursor``, which goes on after ``row_id``. ``listed``: the ids of the page just read, as the
        listing gave them, ``first`` the number of its first row; ``numbered``: whether the reader is shown such numbers.

        The same page prints the same handle each time, so a repeated result still reads as repeated. A page without a
        row to go on after is told from the one before it by the cursor that led to it."""
        if not cursor:
            return None
        before = self._before
        if row_id is None or not first:
            handle = f"next-{self._tag(self._came_by)}"
        else:
            shown = listed[:listed.index(row_id) + 1]
            place = first + len(shown) - 1
            before = None if before is None else (*before, *shown)
            tag = self._tag_of_row(place, row_id) if before is None else self._tag_of(before)
            handle = f"after{place}-{tag}" if numbered else f"next-{tag}{place:04x}"
        self._offered[handle] = _Printed(cursor, self._shown, before)
        return handle

    def keep(self, handle: str | None, *, page: int | None, cut: bool) -> None:
        """Remember what a page printed for the rest of the list: one of the handles ``after`` gave, or None when the list
        ended with it. ``page``: the page's number, None when it has none."""
        if handle:
            self._run.handles[handle] = self._offered[handle]
        self._shown.cut = self._shown.cut or cut
        if page is not None:
            # A page shown again may end at another row, and the pages known after it began where it ended before.
            opens = {n: h for n, h in self._shown.opens.items() if n <= page}
            self._shown.opens = opens | ({page + 1: handle} if handle else {})
            self._shown.end = None if handle else page

    def resume(self, cursor: str | None, page: int) -> tuple[str | None, str | None, int | None]:
        """The page a call asks for, by ``cursor`` or else by number: its handle, the cursor to read it with and its
        number, each None where there is none. A handle without a cursor is one this run did not print for this list
        (``reopen``).

        A page asked for by number starts after the last row the page before it showed, which may be fewer than its
        limit."""
        if cursor and not is_page_handle(cursor):
            return None, cursor, None
        if cursor:
            handle = cursor.strip()
            page = next((number for number, opened_by in self._listing.opens.items() if opened_by == handle), 0)
        else:
            handle = self._listing.opens.get(page)
            self._before = () if page <= 1 else None
        printed = self._run.handles.get(handle) if handle else None
        if printed is None or printed.listing is not self._listing:
            return handle, None, page or None
        self._came_by, self._before = handle, printed.before
        return handle, printed.cursor, page or None

    def cannot_count_to(self, page: int) -> bool:
        """Whether nobody can say where page ``page`` starts: a page before it showed fewer rows than its limit. Past the
        page the list ended with, its number says enough: there is nothing on it."""
        if page <= 1 or page in self._listing.opens or (self._listing.end and page > self._listing.end):
            return False
        return self._listing.cut

    def way_on(self, failed: str | None) -> str:
        """What to do after a page that could not be read: go on from the furthest page known, unless its handle is the
        one that ``failed``, or else start the list again."""
        opens, tool = self._listing.opens, self._listing.tool
        if opens and (last := opens[max(opens)]) != failed:
            return f"Go on with {call_text(tool, **self.call, cursor=last)}"
        return start_again(tool, self.call)

    async def reopen(
        self, handle: str,
        read: Callable[[str | None, int], Awaitable[tuple[Sequence[str], Callable[[str], str | None] | None, str | None]]],
    ) -> str | None:
        """The cursor that goes on from a handle printed for an earlier question or by another process; None when it is
        not a handle of this listing or the rows up to its place are no longer the ones it was printed for.
        ``read(cursor, rows)`` reads a page of the listing (None: the first) and gives its row ids, what gives the cursor
        after one of them, and the cursor after the page. A page may hold fewer rows than asked for, or none."""
        place = _place_of(handle)
        if not place or not self._conversation or place > MAX_PAGE_WALK * _REREAD_ROWS or handle in self._run.handles:
            return None
        rows: list[str] = []
        cursor: str | None = None
        for _ in range(MAX_PAGE_WALK):
            row_ids, cursor_after, cursor = await read(cursor, _REREAD_ROWS)
            rows += row_ids
            if len(rows) >= place or not cursor:
                break
        if len(rows) < place or cursor_after is None:
            return None
        before = tuple(rows[:place])
        tag = handle.partition("-")[2][:6]
        if tag not in (self._tag_of(before), self._tag_of_row(place, before[-1])):
            return None
        self._came_by, self._before = handle, before
        return cursor_after(before[-1])


__all__ = [
    "PAGE_HANDLES_KEY", "USUAL_SORT", "ListingPages", "arguments_text", "call_text", "cannot_go_on", "is_page_handle", "whole_call",
]
