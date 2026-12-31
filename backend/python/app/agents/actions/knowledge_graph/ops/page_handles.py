"""Short handles for the paging cursors ``navigate`` and ``list_files`` print.

A knowledge hub cursor is signed and carries its listing's filters, about a thousand characters. A model that copies one
gets a character wrong, the signature does not verify, and the rest of the list cannot be read. So the tools print a
handle instead (``after29-7f3a2c``: go on after row 29) and keep the cursor it stands for in the run's tool state, as
``RecordIdShortener`` keeps short record ids. What a handle opens is the cursor, with every check of its own: whom it was
issued to, and for which place, sources and dates.

A handle goes on with the list it was printed for, filters included. This run keeps that list with it, so a call that
leaves the filters out still gets that list, and so does the next page's handle; a call that names others is refused.
A page asked for by its number goes on in the same way with the list of this run that the call leaves something out of
(``_meant``). Where the call fits more than one list that was shown, the page says which one it is of.

The state ends with the run; the text stays in the conversation. For a handle this run did not print, ``reopen`` reads
the listing the call names again, as the person may read it now, up to the row the handle names, and goes on from there
only when the rows up to it are still the ones the handle was printed for. The six characters are a digest of the
person, the organization, the conversation, the listing with its filters, and those rows, so a handle of anyone or
anything else is refused. That is why every printed call names the list's filters. The characters only tell handles
apart: what may be read is decided by the listing, on every page.

A page asked for by its number, in a run that did not read the pages before it, is counted in limits and says so. It can
only be held to its own rows: its handle names the first of them, and the page it opens says that the rows above were not
checked.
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

# ``after29-7f3a2c``: after rows 1 to 29. ``after51-100-7f3a2c``: after rows 51 to 100, the only ones that were read.
# Where the reader is shown no row numbers, ``next-7f3a2c001d`` says the same as the first, not to be read as a count.
# ``next-7f3a2c`` does not say where to find its place again: after a page without a row or, there, as the second.
_HANDLE = re.compile(r"after(?:(\d+)-)?(\d+)-[0-9a-f]{6}|next-[0-9a-f]{6}([0-9a-f]{4,})?")
# Rows read at a time to reach a row by its number: the most a listing reads at once.
_REREAD_ROWS = 200
# How a file listing is sorted when its call does not say. One that writes this out asks for no other list.
USUAL_SORT = {"sort_by": "updatedAt", "sort_order": "desc"}
# Left out of a call, these leave out no row: a deeper list holds the rows of the others too, whatever their order.
_LEAVE_OUT_NO_ROW = {"depth", "sort_by", "sort_order"}


@dataclass
class _Listing:
    """One list of a run: the call that asks for it and what is known of its pages."""

    tool: str
    key: str  # a digest of everything that decides its rows
    call: dict[str, Any]  # the call's arguments without its page, None where one is not given
    opens: dict[int, str] = field(default_factory=dict)  # page number -> the handle that opens it; 0: after a page without one
    shown: set[int] = field(default_factory=set)  # the numbers of its pages that were shown
    more: bool = True  # whether more follows the page shown last: the list is open, or else it was read to its end
    end: int | None = None  # the number of its last page, where that was shown by its number
    cut: bool = False  # not every page since the first is as long as one limit, so page numbers do not count in limits

    def by_number(self, page: int) -> bool:
        """Whether ``call_for`` asks for page ``page`` by its number."""
        return page not in self.opens and bool(self.shown) and not self.cut

    def call_for(self, page: int) -> str:
        """The call that gives page ``page``. Where pages cannot be counted, it gives the furthest one known before it, or the
        first."""
        if self.by_number(page):
            return call_text(self.tool, **self.call, page=page)
        known = [number for number in self.opens if number <= page]
        return call_text(self.tool, **self.call, cursor=self.opens[max(known)] if known else None)


@dataclass(frozen=True)
class _Printed:
    """What a handle of this run stands for."""

    cursor: str
    listing: _Listing
    before: tuple[str, ...]  # the ids of the rows it goes on after: the ones that were read up to there without a gap


@dataclass
class _Run:
    handles: dict[str, _Printed] = field(default_factory=dict)
    listings: dict[str, _Listing] = field(default_factory=dict)
    offered: set[tuple[str, int]] = field(default_factory=set)  # the lists and pages that ``which_list`` printed numbered calls for


def is_page_handle(cursor: str | None) -> bool:
    return bool(cursor and _HANDLE.fullmatch(cursor.strip()))


def _rows_of(handle: str) -> tuple[int, int]:
    """The numbers of the first and the last row a handle was printed for, the last one 0 where it tells none."""
    found = _HANDLE.fullmatch(handle)
    return (int(found[1] or 1), int(found[2] or 0) or int(found[3] or "0", 16)) if found else (1, 0)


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


def _names_no_other(call: dict[str, Any], its: dict[str, Any]) -> bool:
    """Whether ``call`` names nothing that the list opened with the call ``its`` does not have. A limit is no difference."""
    asked = {name: value for name, value in call.items() if value is not None and name != "limit"}
    return all(value == (its.get(name) or USUAL_SORT.get(name)) for name, value in asked.items())


def _left_out(call: dict[str, Any], its: dict[str, Any]) -> dict[str, Any]:
    """What ``call`` leaves out of the call ``its``, with which a list of the same node was opened. A limit is no difference."""
    return {name: value for name, value in its.items() if value is not None and call.get(name) is None and name not in ("node_id", "limit")}


def _fitting(run: _Run, tool: str, call: dict[str, Any]) -> list[_Listing]:
    """The lists of this run that ``call`` can mean by its words: it names nothing that they do not have. Only such as were
    shown: by a number, or by a cursor that goes on or has read them to their end."""
    return [
        one for one in run.listings.values()
        if (one.shown or one.opens or not one.more) and one.tool == tool and one.call.get("node_id") == call.get("node_id")
        and _names_no_other(call, one.call)
    ]


def _meant(state: dict[str, Any], tool: str, cursor: str | None, call: dict[str, Any], page: int) -> list[_Listing]:
    """The lists of this run that a call can go on with; none where it opens the list of its own arguments.

    What the call leaves out makes it no other list. A cursor keeps its page's filters, as the tool's description says: a
    handle goes on with the list it was printed for. And models ask for page 2 without the ``depth`` they opened the list
    with: a number goes on with a list of the same node that is not read to its end. One that is tells only of the rows it
    holds: it is meant where the call names it, or leaves out nothing that would leave out a row."""
    run: _Run | None = state.get(PAGE_HANDLES_KEY)
    if run is None or (not cursor and page <= 1):
        return []
    if cursor:
        printed = run.handles.get(cursor.strip())
        return [printed.listing] if printed and printed.listing.tool == tool and _names_no_other(call, printed.listing.call) else []
    lists = _fitting(run, tool, call)
    # A call that was printed to choose with names its list whole, and stays the call of that one. It is not asked about again.
    if chosen := [one for one in lists if (one.key, page) in run.offered and not _left_out(call, one.call)]:
        return chosen
    if unread := [one for one in lists if one.more]:
        return unread
    # One that only cursors went on with has no page with a number to tell of.
    ended = [one for one in reversed(lists) if one.shown and _left_out(call, one.call).keys() <= _LEAVE_OUT_NO_ROW]
    return sorted(ended, key=lambda one: len(_left_out(call, one.call)))[:1]


def which_list(state: dict[str, Any], tool: str, cursor: str | None, call: dict[str, Any], page: int) -> str | None:
    """Asked back, instead of a guess, where a page number can mean more than one list; None where it means one."""
    lists = _meant(state, tool, cursor, call, page)
    if len(lists) <= 1:
        return None
    state[PAGE_HANDLES_KEY].offered.update((one.key, page) for one in lists if one.by_number(page))
    return (
        f"Page {page} of which list? You opened {len(lists)} lists that this call can mean, and none is read to its end. "
        f"Call the one you mean: {'; or: '.join(one.call_for(page) for one in lists)}"
    )


def _filled(call: dict[str, Any], lists: list[_Listing]) -> dict[str, Any]:
    its = lists[0].call if len(lists) == 1 else {}
    given = {name: value for name, value in call.items() if value is not None and value != USUAL_SORT.get(name)}
    return dict.fromkeys(call) | its | given


def whole_call(state: dict[str, Any], tool: str, cursor: str | None, call: dict[str, Any], page: int = 1) -> dict[str, Any]:
    """``call`` with what it leaves out of the list it goes on with, and without a usual sort it writes out."""
    return _filled(call, _meant(state, tool, cursor, call, page))


class ListingPages:
    """The pages of the list a call reads: the one of this run that it goes on with (``_meant``), or else the one its own
    arguments (``call``) ask for. ``question`` is everything that decides which rows that one has; ``cursors``: whether
    its pages print any."""

    def __init__(
        self, state: dict[str, Any], org_id: str, tool: str, question: Sequence[object], call: dict[str, Any],
        cursor: str | None, page: int = 1, *, cursors: bool = True,
    ) -> None:
        self._run: _Run = state.setdefault(PAGE_HANDLES_KEY, _Run())
        self._conversation = state.get("conversation_id")
        lists = _meant(state, tool, cursor, call, page)
        self.call = _filled(call, lists)
        self._listing = lists[0] if len(lists) == 1 else self._known(tool, [
            org_id, token_user_id_of(state), knowledge_user_id_of(state), self._conversation, tool, *question,
        ])
        self._cursors = cursors
        # Which list a page asked for by its number is of, where the call fits another one that was shown: never left unsaid.
        self._left_out = {} if cursor else _left_out(call, self._listing.call)
        others = [] if cursor or page <= 1 else [one for one in _fitting(self._run, tool, call) if one is not self._listing]
        self._which = ""
        if self._left_out:
            self._which = f" of the list opened with {arguments_text(**self._left_out)}"
        elif others:
            theirs = {name: value for one in others for name, value in _left_out(call, one.call).items()}
            # Only the list of a full cursor can have the same words: the others are in the cursor.
            self._which = f" of the list without {arguments_text(**theirs) or 'the filters of that cursor'}"
        # The line above the page, where the call and the rows do not tell all: which list it is of, how it was counted, or
        # what was not checked.
        self.said_first = f"(Page {page}{self._which}.)" if self._which else ""
        # A full cursor carries filters of its own, which the call need not name: its pages are of a list only this run knows.
        full = cursor if cursor and not is_page_handle(cursor) else None
        self._shown = self._known(tool, [self._listing.key, full]) if full else self._listing
        # Of the page this call reads: the cursor it is read with, and the rows before it (``_Printed.before``).
        self._came_by: str | None = full
        self._before: tuple[str, ...] = ()
        self._offered: dict[str, _Printed] = {}

    def _known(self, tool: str, question: Sequence[object]) -> _Listing:
        key = canonical_sha256(list(question))
        return self._run.listings.setdefault(key, _Listing(tool, key, self.call))

    def _tag(self, *names: object) -> str:
        return canonical_sha256([self._shown.key, *names])[:6]

    def _handle_after(self, place: int, rows: Sequence[str], *, numbered: bool) -> str:
        """The handle that goes on after row ``place``, the last of ``rows``. Its check characters are of all of them,
        whatever order they stand in: a row that only moved among them was read."""
        first, tag = place - len(rows) + 1, self._tag(sorted(rows))
        if numbered:
            return f"after{place}-{tag}" if first == 1 else f"after{first}-{place}-{tag}"
        return f"next-{tag}{place:04x}" if first == 1 else f"next-{tag}"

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
            before = (*before, *shown)
            handle = self._handle_after(first + len(shown) - 1, before, numbered=numbered)
        self._offered[handle] = _Printed(cursor, self._shown, before)
        return handle

    def _another_limit(self) -> bool:
        """Whether this call's limit is not the one of the list's page shown last."""
        return bool(self._shown.shown) and self.call.get("limit") != self._shown.call.get("limit")

    def keep(self, handle: str | None, *, page: int | None, cut: bool, more: bool = False, empty: bool = False) -> None:
        """Remember what a page printed for the rest of the list: one of the handles ``after`` gave, or None when the list
        ended with it, or else ``more`` is to be read of it. ``page``: the page's number, None when it has none. ``empty``: it
        was asked for by its number and lies past the end, which does not tell that the pages before it were read."""
        its = self._shown
        if handle:
            self._run.handles[handle] = self._offered[handle]
        # No page of a full cursor's list can be asked for by its number: that would read the list without the cursor's filters.
        its.cut = cut or its is not self._listing or (page != 1 and (its.cut or self._another_limit()))
        # A limit that a later call leaves out is the one of the page before it.
        its.call = self.call
        its.more = bool(handle or more or (empty and its.more))
        if page is not None:
            # A page shown again may end at another row, and the pages known after it began where it ended before.
            opens = {n: h for n, h in its.opens.items() if n <= page}
            its.opens = opens | ({page + 1: handle} if handle else {})
            its.end = None if handle or more or empty else page
            its.shown = {n for n in its.shown if n < page} | {page}
            # The list shown last comes last.
            self._run.listings[its.key] = self._run.listings.pop(its.key)
        else:
            # Without a number: it went on by an older cursor, or by a full one.
            its.opens = {n: h for n, h in its.opens.items() if n} | ({0: handle} if handle else {})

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
            page = max((number for number, opened_by in self._listing.opens.items() if opened_by == handle), default=0)
        else:
            handle = self._listing.opens.get(page)
            if page > 1 and not handle and 1 not in self._listing.shown:
                self.said_first = f"(Page {page}{self._which} is counted as if every page before it had shown as many rows as this call's limit." + (
                    " If one showed fewer, rows may be missing in between: go on with the cursor printed with that one instead.)"
                    if self._cursors else ")"
                )
        printed = self._run.handles.get(handle) if handle else None
        if printed is None or printed.listing is not self._listing:
            return handle, None, page or None
        self._came_by, self._before = handle, printed.before
        return handle, printed.cursor, page or None

    def instead_of(self, page: int, *, filled: bool = False) -> tuple[bool, str] | None:
        """What a tool answers instead of page ``page``; None where the page can be read by its number.

        The list may have ended before it. Or nobody can say where it starts: the pages before it are not all as long as this
        call's limit, or the call leaves out filters, and the tool does not fill them in (``filled``). Where pages cannot be
        counted, the end tells something only when every page up to it was shown."""
        its = self._listing
        if page <= 1:
            return None
        counts = not (its.cut or self._another_limit())
        if its.end and page > its.end and (counts or its.shown.issuperset(range(1, its.end))):
            return True, f"There is no page {page}{self._which}: the list ended on an earlier page."
        if not counts or (self._left_out and not filled):
            return False, f"Page {page} of this list is not known yet: a page starts where the one before it ended. {self.way_on(None)}"
        return None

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
        not a handle of this listing or its rows are no longer the ones it was printed for.
        ``read(cursor, rows)`` reads a page of the listing (None: the first) and gives its row ids, what gives the cursor
        after one of them, and the cursor after the page. A page may hold fewer rows than asked for, or none."""
        first, place = _rows_of(handle)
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
        before = tuple(rows[first - 1:place])
        if handle != self._handle_after(place, before, numbered=handle.startswith("after")):
            return None
        if first > 1:
            self.said_first = (
                f"(Only rows {first}-{place} were checked for changes, not rows 1-{first - 1}. If the answer needs those too, "
                f"start the list again: {call_text(self._listing.tool, **self.call)}.)"
            )
        self._came_by, self._before = handle, before
        return cursor_after(before[-1])


__all__ = [
    "PAGE_HANDLES_KEY", "USUAL_SORT", "ListingPages", "arguments_text", "call_text", "cannot_go_on", "is_page_handle", "which_list",
    "whole_call",
]
