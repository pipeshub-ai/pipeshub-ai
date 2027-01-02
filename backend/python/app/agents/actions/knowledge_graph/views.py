"""Pure flat-text renderer for NavigationView and LookupResult.

No I/O — takes models and produces strings. Deterministic and snapshot-testable.

Design goals:
- Self-teaching: the output tells the model exactly what to call next.
- Token-efficient: no repetition, caps on every collection.
- Small-model safe: one output grammar, Record ID always labelled.

`navigate(depth=2|3)` fetches all descendants up to `depth` levels in a
single query (`GraphNavigator`/`KnowledgeHubService.get_nodes()`) and
returns them as a flat list sorted by source creation date, each row
carrying its own `level` (backfilled via `get_node_depths_batch()`).
Rendered here as a flat listing with a `| Level N` marker for rows below
the top level — no nesting/indentation.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from app.utils.not_indexed import (
    is_not_indexed,
    is_readable_on_request,
    not_indexed_note,
)
from app.utils.time_conversion import utc_day
from harness_core.context.results import cut_marker, register_result_cut

from .models import (
    EARLIER_IN_THREAD,
    LATER_IN_THREAD,
    LookupMatch,
    LookupResult,
    NavigationView,
    NodeRef,
    NodeRow,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.utils.chat_helpers import RecordIdShortener

_MAX_NAME_LEN = 80
# A lookup is cut at this size. A navigate listing never drops a row: its next
# call resumes after the whole page, so a row cut here would never be shown.
# Rows are shortened to fit instead (`_fit_rows`), and a page that does not fit
# even then runs past it, bounded by `limit`.
_MAX_RESPONSE_BYTES = 25_000
# Cap on ids named in one read hint. Matches `build_candidates`' max_candidates
# so both paths offer the model the same number of records to read at once.
_MAX_READ_HINT_IDS = 8
_TRUNCATION_LINE = "... (output truncated — look up fewer identifiers per call, or add connector_name=)"
ROWS_SHORTENED_NOTE = "(Some rows are shortened so that all of this page fits; open a row to see all its details.)"
_HEAD_CUT_LINE = "… (details shortened)"
# A longer line of the opened record's metadata may be clipped; a shorter one never is.
_MIN_LINE_BYTES = 120
# A longer link is left out: a clipped one would not open.
_MAX_URL_CHARS = 2_000
_URL_TOO_LONG = "(too long to show)"
# How `Record.to_llm_context()` starts the line with the record's link.
_URL_LINE = "Web URL: "
# What a new listing's cursor may take beyond the one a cut listing printed.
_CURSOR_CHARS = 1_024
# Room navigate keeps under its caller's cap for what it writes after a listing (its note on unnamed sources)
# and a step footer.
LISTING_RESERVE_CHARS = 500
# The most Citation IDs add around one row: the note on citing and the IDs themselves.
_CITATION_CHARS = 400
# The most `cut_listing` writes after the rows it keeps.
_CUT_NOTE_CHARS = 420
# How the line starts that says a page is not the whole list: a model that read only "Children 1-29 of 127" counted 29.
NOT_THE_WHOLE_LIST = "NOT THE WHOLE LIST: "
# Said when not one row, or no next call, fits what is left of the model's context: advice that works then.
NO_ROOM_NOTE = (
    "This list does not fit in what is left of this conversation, so it is not shown, and listing it again will "
    "not help. Say so, and suggest a narrower question or a new chat."
)
# Printed with a listing whose cursors could not be signed: it cannot go on after a row in the middle of its page.
NO_CURSOR_NOTE = "(To see fewer rows at a time, list again from page 1 with a smaller limit.)"
# The same for a page already as short as a page may be.
NO_SHORTER_PAGE_NOTE = "(A page cannot be shorter than this: to see fewer rows, list one folder, type or date range.)"
# The node type of a project, team, space or channel.
_CONTAINER = "recordGroup"
# The fewest children `navigate` lists on a page, whatever limit is asked for.
MIN_PAGE_ROWS = 50
PREPARING = "This source is still being prepared, so nothing can be listed yet. Try again in a moment."
# What to do about a page that is not the whole list: a long one is read on only where the answer needs all of it.
REST_CALL = (
    "To count them or name them all, call {call}, until no such line is printed; otherwise say that there are more."
)


def not_the_whole_list(first: int | None, last: int | None, total: str) -> str:
    """What a page with more of the list after it says of itself: the rows it shows and how many follow. ``total`` as
    the heading prints it: " of 127", " of at least 10000", or "" where it is not shown."""
    if not first or not last:
        return f"{NOT_THE_WHOLE_LIST}more rows follow."
    exact = re.fullmatch(r" of (\d+)", total)
    left = int(exact[1]) - last if exact else 0
    return f"{NOT_THE_WHOLE_LIST}{first}-{last}{total} shown, {f'{left} more' if left > 0 else 'more follow'}."


def _more_below(view: NavigationView) -> str:
    """Said at the total of a page of direct children when one of its rows has children of its own. Read as the size of the
    whole, "191" left out the 59 sub-tasks below the records, and "3" left out the three teams inside the top ones."""
    if view.count_call is None or not view.direct:
        return ""
    records = any(row.is_record and row.has_children for row in view.rows)
    # Whether a container holds records or more containers is not on its row, hence "may".
    containers = any(row.node_type == _CONTAINER and row.has_children for row in view.rows)
    if not records and not containers:
        return ""
    pag = view.pagination
    counted = pag is not None and pag.total > 0 and not view.rows_filtered
    listed = f"{'At least ' if pag.total_capped else ''}{pag.total} directly here" if counted else "Only what lies directly here"
    said = ""
    if records:
        said = "; more lies below the rows with children: depth=2 lists it" + (
            f"; to count, use {view.count_call}" if view.count_call else "")
    if containers:
        said += (
            "; a container with children may hold more containers (such as sub-teams), not listed here: "
            f'navigate({_same_node(view)}node_types=["{_CONTAINER}"], depth=3) lists those too'
        )
    return f"{listed}{said}."


def unnamed_sources_note(count: int) -> str:
    """What a listing says in place of the sources the run may not name (`nameable_source_ids`)."""
    return (
        f"{count} other source{'s' if count != 1 else ''} not listed: other people read this answer. "
        "A search without source_ids covers them."
    )
# Kept out of the system prompt: only a turn that lists records needs it. A real
# id from the listing as the example is what gets a small model to cite at all.
CITE_NOTE = (
    "Cite a fact this listing states about a record (its name, dates, status, or a value it matched) with that "
    "row's cite id, e.g. [source]({ref}). It backs only what the listing shows, never what "
    "the record says: read the record first for that."
)


def _flat(text: str) -> str:
    """`text` on one line, so a value cannot pass for a row or a heading of the listing."""
    return " ".join(text.splitlines())


def _trunc(name: str, n: int = _MAX_NAME_LEN) -> str:
    name = _flat(name)
    if len(name) <= n:
        return name
    return name[: n - 1] + "…"


def _link(url: str) -> str:
    return _flat(url) if len(url) <= _MAX_URL_CHARS else _URL_TOO_LONG


def _compact_date(epoch_ms: int | None) -> str | None:
    """`YYYY-MM-DD` for a source timestamp — date only (no time) to keep
    each row cheap in tokens; the full timestamp is already available via
    `fetch_record`/`Record.to_llm_context()` for whichever row the model
    reads next. None/0 (missing-timestamp sentinel — see
    `navigator._node_item_to_row`) renders nothing."""
    if not epoch_ms:
        return None
    return utc_day(epoch_ms)


def _short(node_id: str, shortener: "RecordIdShortener | None") -> str:
    """Shorten `node_id` via `shortener` when one is supplied (TEMPORARY
    token-savings experiment — see `RecordIdShortener`), else pass through
    unchanged. Every id this renderer prints goes through this so the
    model only ever sees one id per record, no matter which tool call
    surfaced it first."""
    return shortener.get_or_create_short_id(node_id) if shortener is not None else node_id


def _read_hint(
    record_ids: list[str], shortener: "RecordIdShortener | None" = None, what: str = "the content",
) -> str:
    """The read step of find → navigate → read.

    `knowledgegraph__fetch_record` is registered as soon as one of these tools
    reports a Record ID (see `hooks/citations.py`), so naming it here is a
    call the model can actually make on its next turn.
    """
    ids = ", ".join(f'"{_short(rid, shortener)}"' for rid in record_ids)
    return f"knowledgegraph__fetch_record(record_ids=[{ids}]) to read {what}"


def _thread_hint(
    view: NavigationView, related: list[NodeRow], shortener: "RecordIdShortener | None",
) -> str | None:
    """The call that reads an opened mail with those of the mails around it that are shown, oldest first; None without any."""
    earlier, later = (
        [row.id for row in related if (row.detail or "").startswith(side)]
        for side in (EARLIER_IN_THREAD, LATER_IN_THREAD)
    )
    if view.current is None or not (earlier or later):
        return None
    mails = [*earlier, view.current.id, *later]
    first = max(0, min(len(earlier) - _MAX_READ_HINT_IDS // 2, len(mails) - _MAX_READ_HINT_IDS))
    return _read_hint(mails[first:first + _MAX_READ_HINT_IDS], shortener, "this mail thread in order")


# Which optional parts of a row are kept first when a page has to be shortened.
# The URL goes first: the row's id and cite id already identify the record.
_KEEP_DETAIL, _KEEP_CREATED, _KEEP_SUMMARY, _KEEP_MODIFIED, _KEEP_URL = range(1, 6)
# A summary cut shorter than this says nothing.
_MIN_SUMMARY_BYTES = 24


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _clip(text: str, max_bytes: int) -> str:
    """`text` within `max_bytes` bytes, marked where it was cut."""
    if _size(text) <= max_bytes:
        return text
    kept = text.encode("utf-8")[: max(max_bytes - _size("…"), 0)]
    return kept.decode("utf-8", errors="ignore") + "…"


def _clip_line(line: str, max_bytes: int) -> str:
    """A line of a record's metadata within `max_bytes`. A link is left out instead: a clipped one would not open."""
    if line.startswith(_URL_LINE) and _size(line) > max_bytes:
        return _URL_LINE + _URL_TOO_LONG
    return _clip(line, max_bytes)


def _row_parts(
    row: NodeRow,
    shortener: "RecordIdShortener | None",
    cite: str | None,
) -> list[tuple[int, str]]:
    """A row's parts in print order, each with its keep priority (0: always printed)."""
    id_label = row.display_id_label.lower().replace(" ", "_")  # record_id or node_id
    parts = [
        (0, f"[{row.node_type}/{_trunc(row.sub_type or '?')}]"),
        (0, _trunc(row.name)),
        (0, f"| {id_label}={_short(row.id, shortener)}"),
    ]
    if cite:
        parts.append((0, f"| cite={cite}"))
    if row.level > 1:
        parts.append((0, f"| Level {row.level}"))
    created_label = _compact_date(row.source_created_at)
    if created_label:
        parts.append((_KEEP_CREATED, f"| {'uploaded' if row.upload_dated else 'created'}: {created_label}"))
    modified_label = _compact_date(row.source_modified_at)
    if modified_label and modified_label != created_label and not row.upload_dated:
        parts.append((_KEEP_MODIFIED, f"| modified: {modified_label}"))
    if row.detail:
        parts.append((_KEEP_DETAIL, f"| {_flat(row.detail)}"))
    if row.web_url:
        parts.append((_KEEP_URL, f"| url={_link(row.web_url)}"))
    if row.context_summary:
        parts.append((_KEEP_SUMMARY, f"| {_flat(row.context_summary)}"))
    if row.has_children:
        parts.append((0, "| has children"))
    return parts


def _join_row(parts: list[tuple[int, str]], indent: int = 0) -> str:
    return "  " * indent + "- " + " ".join(text for _, text in parts)


def _row_line(
    row: NodeRow,
    shortener: "RecordIdShortener | None" = None,
    indent: int = 0,
    cite: str | None = None,
) -> str:
    """Render one listing row.

    A depth>=2 flat-descendants listing (see `GraphNavigator.navigate`)
    carries `row.level` > 1 for rows below the immediate parent — shown
    inline as `| Level N` since rows are no longer nested/indented.
    """
    return _join_row(_row_parts(row, shortener, cite), indent)


def _shortened_parts(parts: list[tuple[int, str]], max_bytes: int) -> list[tuple[int, str]]:
    """The row's parts within `max_bytes`, or just its always-printed ones when those alone are longer."""
    kept = {i: text for i, (priority, text) in enumerate(parts) if not priority}
    room = max_bytes - _size(_join_row([(0, text) for text in kept.values()]))
    for priority, i, text in sorted((priority, i, text) for i, (priority, text) in enumerate(parts) if priority):
        fits = _size(text) + 1 <= room
        if not fits and (priority != _KEEP_SUMMARY or room - 1 < _MIN_SUMMARY_BYTES):
            continue
        kept[i] = text if fits else _clip(text, room - 1)
        room -= _size(kept[i]) + 1
    return [(parts[i][0], kept[i]) for i in sorted(kept)]


def _as_printed(row: NodeRow, parts: list[tuple[int, str]]) -> NodeRow:
    """`row` holding only the dates and summary that its printed `parts` state."""
    printed = dict(parts)
    summary = printed.get(_KEEP_SUMMARY)
    return row.model_copy(update={
        "source_created_at": row.source_created_at if _KEEP_CREATED in printed else None,
        "source_modified_at": row.source_modified_at if _KEEP_MODIFIED in printed else None,
        "context_summary": summary.removeprefix("| ") if summary else None,
    })


def _ceiling(floors: list[int], sizes: list[int], budget: int) -> int:
    """The highest size no entry may exceed, its own floor apart, for them all to fit `budget`."""
    low, high = 0, max(sizes, default=0)
    while low < high:
        ceiling = (low + high + 1) // 2
        if sum(max(floor, min(size, ceiling)) for floor, size in zip(floors, sizes)) <= budget:
            low = ceiling
        else:
            high = ceiling - 1
    return low


def _fit_rows(rows: list[list[tuple[int, str]]], budget: int) -> tuple[list[list[tuple[int, str]]], bool]:
    """The parts each row's line prints, within `budget` bytes where that can be done without
    dropping a row, and whether any row was shortened for it.

    Every row gets the same ceiling, the highest that fits, so short rows stay
    whole and only the long ones give something up.
    """
    full = [_join_row(parts) for parts in rows]
    sizes = [_size(line) + 1 for line in full]
    if sum(sizes) <= budget:
        return rows, False
    floors = [_size(_join_row([part for part in parts if not part[0]])) + 1 for parts in rows]
    low = _ceiling(floors, sizes, budget)
    printed = [parts if size <= low else _shortened_parts(parts, low - 1) for parts, size in zip(rows, sizes)]
    return printed, printed != rows


def _cut_block(block_lines: list[str], max_bytes: int) -> list[str]:
    """The opened record's metadata within about `max_bytes`: long lines are
    clipped and short ones kept, so a ticket's status or a mail's copy list
    survives a long summary. A block of too many lines for that also loses lines
    from the end, its `* Field:` lines last and its first two never."""
    sizes = [_size(line) + 1 for line in block_lines]
    if sum(sizes) <= max_bytes:
        return block_lines
    room = max_bytes - _size(_HEAD_CUT_LINE) - 1
    floors = [min(size, _MIN_LINE_BYTES) for size in sizes]
    limit = max(_ceiling(floors, sizes, room), _MIN_LINE_BYTES)
    kept = [_clip_line(line, limit - 1) for line in block_lines]
    over = sum(_size(line) + 1 for line in kept) - room
    for fields in (False, True):
        for index in range(len(kept) - 1, _name_line(block_lines), -1):
            if over > 0 and kept[index].startswith("* ") is fields:
                over -= _size(kept.pop(index)) + 1
    return [*kept, _HEAD_CUT_LINE]


# ---------------------------------------------------------------------------
# navigate() output
# ---------------------------------------------------------------------------


def _name_line(block_lines: list[str]) -> int:
    """Index of a `Record.to_llm_context()` block's `Name:` line, which follows
    its `Record ID:` line: a node counts as shown once both were emitted."""
    return min(1, len(block_lines) - 1)


def _cap(lines: list[str], owners: list[tuple[int, str]]) -> tuple[str, list[str]]:
    """Join and strip `lines`, cut at `_MAX_RESPONSE_BYTES`, and list the ids whose own
    line (`owners`: line index, id) was emitted whole, in emission order.

    Taken from the structure rather than parsed back out of the text, so a
    name or summary that spells out another node's id cannot count for it.
    """
    joined = "\n".join(lines)
    text = joined.strip()
    lead = len(joined.encode("utf-8")) - len(joined.lstrip().encode("utf-8"))
    encoded = text.encode("utf-8")
    if len(encoded) <= _MAX_RESPONSE_BYTES:
        return text, list(dict.fromkeys(rid for _, rid in owners))
    text = encoded[:_MAX_RESPONSE_BYTES].decode("utf-8", errors="ignore") + "\n" + _TRUNCATION_LINE
    kept: list[bool] = []
    start = 0
    for line in lines:
        end = start + len(line.encode("utf-8"))
        kept.append(end - lead <= _MAX_RESPONSE_BYTES)
        start = end + 1
    emitted = list(dict.fromkeys(rid for index, rid in owners if kept[index]))
    return text, emitted


def _list_arguments(view: NavigationView) -> str:
    """What a call for another page repeats of the list's own call: without its filters it would list something else."""
    return f"{view.list_arguments}, " if view.list_arguments else ""


def _same_node(view: NavigationView) -> str:
    """The node in a call for another page of its list. The whole id: a short one (``RecordIdShortener``) is known to this
    run alone, and the call may be made in a later question."""
    return f'node_id="{view.current.id}", ' if view.current else ""


def _past_the_end(view: NavigationView) -> str:
    """What a later page without rows says: not that the node has no children, which its earlier pages show."""
    pag = view.pagination
    # The total and the positions of a filtered list count children that the filter leaves out.
    filtered = "no matching children on this page, and no page after it" if view.rows_filtered else ""
    if pag is None or not pag.page:
        return filtered or "no more children: the page before this one was the last"
    has = f"it has {pag.total} children" if pag.total > 0 else "it is shorter"
    said = filtered or (
        f"nothing on page {pag.page}: with limit={pag.limit} it starts after row {(pag.page - 1) * pag.limit} of this list, "
        f"and {has}"
    )
    return f"{said}. Call navigate({_same_node(view)}{_list_arguments(view)}page=1) for the first page"


def render_navigation_view(
    view: NavigationView,
    page: int,
    shortener: "RecordIdShortener | None" = None,
) -> str:
    """`render_navigation_view_with_ids` without the emitted ids."""
    return render_navigation_view_with_ids(view, page, shortener)[0]


def render_navigation_view_with_ids(
    view: NavigationView,
    page: int,
    shortener: "RecordIdShortener | None" = None,
    cite_refs: Mapping[str, str] | None = None,
    max_chars: int | None = None,
    shortened_to: dict[str, NodeRow | str] | None = None,
) -> tuple[str, list[str]]:
    """Render a NavigationView to the flat-text format the agent sees, plus
    the ids of the nodes whose own line made it past the byte cap, in the
    order they were emitted (the viewed node first).

    page > 1 omits header / breadcrumbs / related to save tokens.
    Record nodes print their full `Record.to_llm_context()` block and a
    `Next:` hint for reading their content, so a walk down a hierarchy ends
    somewhere the model can act on rather than at a bare id.
    Every row of the page is printed: `Children A-B` and the `Next:` call
    count the whole page. Past `_MAX_RESPONSE_BYTES` the opened record's
    metadata and the longer rows are shortened to fit, and to `max_chars` when
    that is less (what the caller's context leaves of this answer).

    `shortener` (TEMPORARY token-savings experiment — see
    `RecordIdShortener`) replaces every id this function prints with a
    short `R<n>` label; `context_block` (pre-rendered `Record ID: <id>`
    text) is shortened via its regex-based text path instead.

    `cite_refs` (Record ID -> Citation ID) marks the records an answer may
    cite for what this listing states about them.

    `shortened_to` is filled with what was printed of each record that was
    shortened: its row, or the opened record's metadata block.
    """
    cite_refs = cite_refs or {}
    related = len(view.related)
    def render(target: int) -> tuple[str, list[str]]:
        if shortened_to is not None:
            shortened_to.clear()  # only the last rendering is the answer
        return _render_navigation(view, page, shortener, cite_refs, target, related, shortened_to)

    text, ids = render(_MAX_RESPONSE_BYTES)
    if max_chars is None or len(text) <= max_chars:
        return text, ids
    # `max_chars` counts characters, so a page that fits by it was left alone above, whatever its bytes. One that
    # does not is shortened to as many bytes, never more characters than that; then it shows fewer related items.
    target = min(_MAX_RESPONSE_BYTES, max(max_chars, 1))
    text, ids = render(target)
    while len(text) > max_chars and related and page == 1:
        related -= 1
        text, ids = render(target)
    return text, ids


def _render_navigation(
    view: NavigationView,
    page: int,
    shortener: "RecordIdShortener | None",
    cite_refs: Mapping[str, str],
    target: int,
    related_shown: int,
    shortened_to: dict[str, NodeRow | str] | None,
) -> tuple[str, list[str]]:
    """The listing within `target` bytes where shortening alone can do that, with the first `related_shown`
    related items."""
    lines: list[str] = [view.said_first] if view.said_first else []
    ids: list[str] = []
    block_span: tuple[int, int] | None = None
    # A folder has no content of its own, so no read parses it whatever its status says.
    status = view.indexing_status
    if view.current and view.current.node_type == "folder" and is_not_indexed(status):
        status = "FOLDER"

    if page == 1:
        # Breadcrumbs line
        if view.breadcrumbs or view.current:
            crumb_parts = []
            for bc in view.breadcrumbs:
                crumb_parts.append(f"{_trunc(bc.name)} ({bc.node_type}, id={_short(bc.id, shortener)})")
            if view.current:
                crumb_parts.append(
                    f"{_trunc(view.current.name)} ({view.current.node_type}, id={_short(view.current.id, shortener)})"
                )
            lines.append("Path: " + " > ".join(crumb_parts))
        else:
            lines.append("Path: (root)")

        # Current node header — `context_block` (Record.to_llm_context(),
        # carrying the type-specific `* Status`/`* Assignee`/`* Priority`
        # lines) supersedes the identity-only header when the navigator
        # could load the record. Same precedence as `_render_match`.
        if view.current:
            cur = view.current
            if view.context_block:
                context_block = view.context_block
                if shortener is not None:
                    context_block = shortener.shorten_record_ids_in_text(context_block)
                # A line of the record's own text that reads as this listing's heading would be taken for it by
                # `cut_listing`.
                block_lines = [
                    f" {line}" if _ROWS_HEADER.fullmatch(line) else line for line in context_block.split("\n")
                ]
                ids.append(cur.id)
                block_span = (len(lines), len(lines) + len(block_lines))
                lines.extend(block_lines)
                if cur.id in cite_refs:
                    lines.append(f"Citation ID: {cite_refs[cur.id]}")
                if is_not_indexed(status):
                    lines.extend(not_indexed_note(status, name=_trunc(cur.name), listing=True).split("\n"))
            else:
                lines.append(f"Node: {_trunc(cur.name)}")
                type_str = f"{cur.node_type}/{cur.sub_type}" if cur.sub_type else cur.node_type
                connector_str = f"Connector: {_trunc(view.connector)}" if view.connector else ""
                unindexed = is_not_indexed(view.indexing_status)
                indexed_str = (
                    f"Indexed: {view.indexing_status}"
                    if view.indexing_status and not unindexed else ""
                )
                meta = " | ".join(filter(None, [f"Type: {type_str}", connector_str, indexed_str]))
                if meta:
                    lines.append(meta)
                ids.append(cur.id)
                lines.append(f"{cur.display_id_label}: {_short(cur.id, shortener)}")
                if view.web_url:
                    lines.append(f"URL: {_link(view.web_url)}")
                if cur.id in cite_refs:
                    lines.append(f"Citation ID: {cite_refs[cur.id]}")
                if unindexed:
                    # Same note as with a context block: it says whether the read
                    # hint below is offered.
                    lines.extend(not_indexed_note(status, name=_trunc(cur.name), listing=True).split("\n"))

    # Children listing
    pag = view.pagination
    related = view.related[:related_shown] if page == 1 else []
    cited_rows = [cite_refs[row.id] for row in (*view.rows, *related) if row.id in cite_refs]
    if cited_rows:
        lines.append("\n" + CITE_NOTE.format(ref=cited_rows[0]))
    shown_start = shown_end = None
    total_label = ""
    if view.rows:
        shown_start = (
            (pag.start_index or ((pag.page - 1) * pag.limit + 1 if pag.page else None))
            if pag and not view.rows_filtered else None
        )
        if below := _more_below(view):
            # Above the heading, which stays right above its rows (``cut_listing``).
            lines.append(f"\n{below}")
        if shown_start:
            shown_end = shown_start + len(view.rows) - 1
            total_label = f" of {'at least ' if pag.total_capped else ''}{pag.total}" if pag.total > 0 else ""
            lines.append(f"\nChildren {shown_start}-{shown_end}{total_label}:")
        else:
            lines.append("\nChildren:")
    elif view.preparing:
        lines.append(f"\n({PREPARING})")
    elif view.rows_filtered and pag and pag.has_next:
        lines.append("\n(no matching children on this page; later pages may hold matches)")
    elif pag and pag.has_next:
        lines.append("\n(nothing to show on this page; more children follow)")
    elif page > 1:
        lines.append(f"\n({_past_the_end(view)})")
    elif view.rows_filtered:
        lines.append("\n(no matching children)")
    elif view.current:
        lines.append("\n(no children)")
    else:
        lines.append("\n(no items at root — no connected apps or no access)")

    # Rows are added last, once the space the rest takes is known.
    rows_at = len(lines)

    # Related (page 1 only)
    if related:
        lines.append("\nRelated:")
    left_out = len(view.related) - len(related) if page == 1 else 0
    if left_out:
        lines.append(f"({left_out} related item{'s' if left_out != 1 else ''} not shown here for lack of room)")

    # Next-step hints
    hints: list[str] = []
    rest = ""
    # Name the child rows, not just `view.current`: the children are what the
    # caller navigated here to discover, and this listing gives their ids and
    # metadata but nothing they say. Hinting at `view.current` alone let a walk
    # down a hierarchy accumulate ids and never read any content. Every id here
    # is already fetchable — `_record_ids_in_view` remembered it. `view.current`
    # is page 1 only (same record on every page); rows go on every page, since
    # each page shows different ones.
    readable: list[str] = []
    if (
        page == 1 and view.current and view.current.is_record and view.current.id and not view.current.is_placeholder
        # Nothing to read yet, unless a read parses it now; the header already says why.
        and (not is_not_indexed(status) or is_readable_on_request(status))
    ):
        readable.append(view.current.id)
    for row in view.rows:
        if row.is_record and row.id and not row.is_placeholder and row.id not in readable:
            readable.append(row.id)
    if readable:
        hints.append(_read_hint(readable[:_MAX_READ_HINT_IDS], shortener))
    if page == 1 and (thread_hint := _thread_hint(view, related, shortener)):
        hints.append(thread_hint)
    if view.rows:
        first_row = view.rows[0]
        id_arg = f'node_id="{_short(first_row.id, shortener)}"'
        hints.append(f'navigate({id_arg}) to open a child')
    # Points back UP the tree — `view.breadcrumbs` is root→parent (not
    # including `current`), so the last entry is the immediate parent.
    # Page 1 only: breadcrumbs aren't recomputed on later pages, and the
    # sibling set doesn't change page to page anyway.
    if page == 1 and view.breadcrumbs:
        parent = view.breadcrumbs[-1]
        hints.append(
            f'navigate(node_id="{_short(parent.id, shortener)}") to see siblings'
        )
    if pag and pag.has_next and (pag.next_cursor or pag.page):
        # The cursor resumes where this page ended, at any depth; page numbers stop at 50.
        more = f'cursor="{pag.next_cursor}"' if pag.next_cursor else f"page={pag.page + 1}"
        for_agent = view.list_arguments is not None
        levels = f", depth={view.depth}" if view.depth > 1 and not for_agent else ""
        call = f"navigate({_same_node(view)}{_list_arguments(view)}{more}{levels}) for more" + (" (later pages may hold matches)" if view.rows_filtered else "")
        hints.append(call)
        if for_agent:
            rest = f"{not_the_whole_list(shown_start, shown_end, total_label)} {REST_CALL.format(call=call)}"
    # Only a numbered page can name the one before it: a page reached by cursor has no number and no cursor back.
    if pag and pag.has_prev and view.current and pag.page and pag.page > 2:
        hints.append(
            f"navigate({_same_node(view)}{_list_arguments(view)}page={pag.page - 1}) to go back"
        )
    if hints:
        lines.append("\nNext: " + " | ".join(hints))
    if rest:
        lines.append("\n" + rest)

    listed = [*view.rows, *related]
    parts = [_row_parts(row, shortener, cite_refs.get(row.id)) for row in listed]
    rest = _size("\n".join(lines)) + 1
    over = rest + sum(_size(_join_row(p)) + 1 for p in parts) - target
    if over > 0 and block_span:
        # A record's metadata gives way before the rows do, down to a third of the cap.
        start, end = block_span
        block = lines[start:end]
        cut = _cut_block(block, max(_size("\n".join(block)) - over, target // 3))
        lines[start:end] = cut
        if shortened_to is not None and cut != block:
            shortened_to[view.current.id] = "\n".join(cut)
        rows_at += len(cut) - len(block)
        rest = _size("\n".join(lines)) + 1
    budget = target - rest
    printed, shortened = _fit_rows(parts, budget)
    if shortened:
        printed, _ = _fit_rows(parts, budget - _size(ROWS_SHORTENED_NOTE) - 1)
    if shortened_to is not None:
        shortened_to.update(
            (row.id, _as_printed(row, kept)) for row, whole, kept in zip(listed, parts, printed) if kept != whole
        )
    row_lines = [_join_row(row_parts) for row_parts in printed]
    children = row_lines[: len(view.rows)]
    if shortened:
        children.append(ROWS_SHORTENED_NOTE)
    # The related rows go under their heading, which is now as far past `rows_at` as before.
    if related:
        heading = lines.index("\nRelated:", rows_at) + 1
        lines[heading:heading] = row_lines[len(view.rows):]
    lines[rows_at:rows_at] = children

    return "\n".join(lines), list(dict.fromkeys([*ids, *(row.id for row in listed)]))


def _trial_citations(view: NavigationView) -> dict[str, str]:
    """As long as any Citation ID the listing may carry, so the real answer is no longer than a trial one."""
    return {node.id: "ref99999" for node in (*view.rows, *view.related, *([view.current] if view.current else []))}


def listing_fits(view: NavigationView, page: int, max_chars: int) -> bool:
    """Whether the answer for `view`, shortened as far as it can be, is within `max_chars` characters."""
    return len(render_navigation_view_with_ids(view, page, None, _trial_citations(view), max_chars)[0]) <= max_chars


def rows_within(view: NavigationView, page: int, max_chars: int) -> int:
    """How many of the view's rows, from the first, an answer of at most `max_chars` characters can list:
    all of them, or the longest run that fits with its own header and next call. At least one.

    Rows are measured as an answer with no such limit prints them: a narrow window means fewer rows, not less of
    each. A run is measured with the cursor it will print (`view.cursor_after`), which carries the listing's own
    filters and so has no bound of its own."""
    total = len(view.rows)
    pag = view.pagination
    if total <= 1 or pag is None:
        return total
    cites = _trial_citations(view)

    def fits(count: int) -> bool:
        trial = view
        if count < total:
            cursor = view.cursor_after(view.rows[count - 1].id) if view.cursor_after else None
            after = pag.model_copy(update={"has_next": True, "next_cursor": cursor or pag.next_cursor})
            trial = view.model_copy(update={"rows": view.rows[:count], "pagination": after})
        return len(render_navigation_view_with_ids(trial, page, None, cites)[0]) <= max_chars

    if fits(total):
        return total
    low, high = 1, total - 1
    while low < high:
        count = (low + high + 1) // 2
        if fits(count):
            low = count
        else:
            high = count - 1
    return low


# ---------------------------------------------------------------------------
# A listing the loop cuts after it was sent
# ---------------------------------------------------------------------------

_ROWS_HEADER = re.compile(r"Children(?: (\d+)-(\d+)((?: of (?:at least )?\d+)?))?:")
# A row as `_row_parts` prints one. Only a header with such a row under it is taken for a listing.
_ROW = re.compile(r"- \[[^\]]*\] .*\| (?:record|node)_id=\S")


_NO_ROOM_FOR_THE_REST = (
    "Listing again will not show more in what is left of this conversation: say so, and suggest a narrower "
    "question or a new chat."
)
_NO_CALL_FOR_THE_REST = "No more of it can be listed in this reply: say which rows it does not cover."


def cut_listing(text: str, limit: int, *, can_call: bool = True) -> str | None:
    """A navigate() answer within `limit` characters, keeping whole rows from the first and saying which are
    left out and how to list them again; None for any other text. The next call it printed goes with the rows
    it would have skipped. `can_call`: the reader may still call tools; otherwise no call is advised."""
    lines = text.split("\n")
    at = next((
        i for i in range(len(lines) - 2, -1, -1)
        if _ROWS_HEADER.fullmatch(lines[i]) and _ROW.match(lines[i + 1])
    ), None)
    if at is None:
        return None
    end = at + 1
    while end < len(lines) and _ROW.match(lines[end]):
        end += 1
    rows = lines[at + 1:end]
    numbered = _ROWS_HEADER.fullmatch(lines[at])
    first, total = (int(numbered[1]), numbered[3]) if numbered and numbered[1] else (None, "")
    # The line with the call for more, the last one first, never a related row whose name reads like one.
    next_call = next((
        line for line in reversed(lines[end:]) if line.startswith((NOT_THE_WHOLE_LIST, "Next: ")) and ") for more" in line
    ), None)

    # Whether listing again here is sure to show a row. Counted on the safe side, everything this answer prints
    # around its rows, one row and, on top of the cursor already among them, one more: the new call's own may be
    # longer. The tool also counts Citation IDs before it knows whether any are given, and keeps a reserve free.
    again = bool(rows) and (
        len("\n".join([*lines[:at + 1], rows[0], *lines[end:]])) + _CURSOR_CHARS + _CITATION_CHARS
        + LISTING_RESERVE_CHARS <= limit
    )
    no_way_on = _NO_ROOM_FOR_THE_REST if can_call else _NO_CALL_FOR_THE_REST
    again = again and can_call
    unsigned = NO_CURSOR_NOTE in lines[end:]
    if NO_SHORTER_PAGE_NOTE in lines[end:]:
        # The same page is all another call could list.
        again = False

    def cut(count: int) -> str:
        head = lines[:at]
        if count:
            label = f"Children {first}-{first + count - 1}{total}:" if first else "Children:"
            head = [*head, label, *rows[:count]]
        kept = "\n".join(head)
        with_next = False
        if not count:
            said = NO_ROOM_NOTE
        elif count < len(rows):
            which = f"Rows {first + count}-{first + len(rows) - 1}" if first else f"{len(rows) - count} rows"
            said = (
                f"{not_the_whole_list(first, first and first + count - 1, total)} "
                f"{which} of this listing are not shown: they were left out to save room. "
            )
            if not again:
                said += no_way_on
            elif unsigned:
                said += "To see them, list again from page 1 with a smaller limit."
            else:
                said += (
                    "To see them, make this same navigate call again (same arguments): it lists as many rows as there "
                    "is room for, with the cursor that goes on from the last of them."
                )
        else:
            said = "Every row above is whole; what followed them was left out to save room."
            if next_call:
                with_next = can_call and (
                    len(kept) + len(cut_marker(len(text))) + len(said) + len(next_call) + 1 <= limit
                )
                if not with_next:
                    said += f" {not_the_whole_list(first, first and first + count - 1, total)} " + (
                        "To get them, make this same navigate call again (same arguments)."
                        if again and not unsigned else no_way_on
                    )
        tail = cut_marker(max(len(text) - len(kept), 0)) + said
        if with_next:
            tail += "\n" + next_call
        return kept[: max(limit - len(tail), 0)] + tail

    low, high = 0, len(rows)
    while low < high:
        count = (low + high + 1) // 2
        # The header and the rows kept, uncut, and what is said after them.
        if len("\n".join([*lines[:at + 1], *rows[:count]])) + _CUT_NOTE_CHARS <= limit:
            low = count
        else:
            high = count - 1
    return cut(low)[:limit]


# The navigate tool's name in a run's calls: only its results are listings to cut by row.
NAVIGATE_TOOL_NAME = "knowledgegraph__navigate"

register_result_cut(NAVIGATE_TOOL_NAME, cut_listing)


# ---------------------------------------------------------------------------
# lookup_record() output
# ---------------------------------------------------------------------------


def _render_match(
    m: LookupMatch, shortener: "RecordIdShortener | None" = None, cite: str | None = None,
) -> list[str]:
    """Render one match: `context_block` (Record.to_llm_context() output —
    already includes Record ID, Name, External ID, Web URL, and any
    type-specific `* Status`/`* Priority`/`* Type`/`* Assignee` lines) when
    present, else the structured fallback for dict-shaped provider returns
    that never populated it."""
    lines: list[str] = []
    if m.context_block:
        context_block = m.context_block
        if shortener is not None:
            context_block = shortener.shorten_record_ids_in_text(context_block)
        lines.append(context_block)
    else:
        lines.append(f"Found: {_trunc(m.name)}")
        type_str = m.record_type or "?"
        connector_str = f"Connector: {m.connector_name}" if m.connector_name else ""
        meta = " | ".join(filter(None, [f"Type: {type_str}", connector_str]))
        if meta:
            lines.append(meta)
        lines.append(f"Record ID: {_short(m.id, shortener)}")
        if m.external_id:
            lines.append(f"External ID: {m.external_id}")
        if m.web_url:
            lines.append(f"URL: {_link(m.web_url)}")
    if cite:
        lines.append(f"Citation ID: {cite}")
    next_hint = f'Next: navigate(node_id="{_short(m.id, shortener)}") to list children and linked records'
    if is_not_indexed(m.indexing_status):
        lines.append(not_indexed_note(m.indexing_status, name=_trunc(m.name), listing=True))
    if is_not_indexed(m.indexing_status) and not is_readable_on_request(m.indexing_status):
        # The record exists; only its content is missing. Pointing at a read
        # that cannot succeed sends the model to search instead, which cannot
        # find it either, and "not found" then reads as "does not exist".
        lines.append(next_hint)
    else:
        lines.append(f"{next_hint} | {_read_hint([m.id], shortener)}")
    return lines


def render_lookup_result(result: LookupResult, shortener: "RecordIdShortener | None" = None) -> str:
    """`render_lookup_result_with_ids` without the emitted ids."""
    return render_lookup_result_with_ids(result, shortener)[0]


def render_lookup_result_with_ids(
    result: LookupResult,
    shortener: "RecordIdShortener | None" = None,
    cite_refs: Mapping[str, str] | None = None,
) -> tuple[str, list[str]]:
    """Render a LookupResult to flat text, plus the ids of the matches whose
    id line made it past the byte cap, in the order they were emitted.

    Found records are listed with their full `Record.to_llm_context()`
    block plus a self-teaching `Next:` hint (same pattern as
    `render_navigation_view`) so a hierarchical hit (epic, project, parent
    page) points the model straight at `navigate()` for its children.
    Misses include the connector types that were searched so the model
    can react intelligently (retry with connector_name=, or use navigate()).
    Denied and not-found produce byte-identical text (no info leak).
    Response is byte-capped at _MAX_RESPONSE_BYTES like navigate() output.

    `shortener` is the TEMPORARY token-savings `RecordIdShortener` — see
    `render_navigation_view`.
    """
    lines: list[str] = []
    owners: list[tuple[int, str]] = []
    starts: list[int] = []

    if result.matches:
        for m in result.matches:
            cite = (cite_refs or {}).get(m.id)
            block = [part for entry in _render_match(m, shortener, cite) for part in entry.split("\n")]
            id_line = _name_line(block) if m.context_block else next(
                i for i, line in enumerate(block) if line.startswith("Record ID: ")
            )
            starts.append(len(lines))
            owners.append((len(lines) + id_line, m.id))
            lines.extend(block)
            if len(result.matches) > 1:
                lines.append(f"Matched by: {m.identifier_used}")
            lines.append("")

    if result.ambiguous:
        lines.append(
            "Multiple accessible records matched one identifier — "
            "use navigate() to browse or add connector_name= to narrow."
        )

    if result.not_found_identifiers:
        for ident in result.not_found_identifiers:
            searched = result.searched_connectors.get(ident) or []
            if searched:
                # Show which connector types were searched so the model can
                # decide whether to retry with a different connector_name.
                searched_str = ", ".join(searched)
                lines.append(f"Not found (or no access): {ident}  [searched: {searched_str}]")
            else:
                lines.append(f"Not found (or no access): {ident}")

    return _cap_whole_matches(lines, owners, starts)


def _cap_whole_matches(
    lines: list[str], owners: list[tuple[int, str]], starts: list[int],
) -> tuple[str, list[str]]:
    """`_cap` for a lookup, which never shows part of a match: a match the cap
    cuts before its own line (its `Record ID:` and `Name:` lines, or its
    `Found:` name and `Record ID:` line) is left out whole, with everything
    after it.

    The ids returned as shown are the ones the answer's label names and the
    model may fetch, so the text must hold no other match's id or name.
    """
    text, emitted = _cap(lines, owners)
    shown = set(emitted)
    cut = next((i for i, (_, rid) in enumerate(owners) if rid not in shown), None)
    if cut is None:
        return text, emitted
    joined = "\n".join(lines)
    lead = len(joined.encode("utf-8")) - len(joined.lstrip().encode("utf-8"))
    before = "\n".join(lines[: starts[cut]])
    if starts[cut] and len(before.encode("utf-8")) + 1 - lead >= _MAX_RESPONSE_BYTES:
        # The cap fell before this match's first line: nothing of it shows, and `_cap`'s text already holds the cap.
        return text, emitted
    kept = before.strip()
    if not kept:
        return _TRUNCATION_LINE, []
    return kept + "\n" + _TRUNCATION_LINE, emitted
