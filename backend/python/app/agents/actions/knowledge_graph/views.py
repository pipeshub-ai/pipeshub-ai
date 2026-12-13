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

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app.utils.not_indexed import (
    is_not_indexed,
    is_readable_on_request,
    not_indexed_note,
)

from .models import LookupMatch, LookupResult, NavigationView, NodeRef, NodeRow

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.utils.chat_helpers import RecordIdShortener

_MAX_NAME_LEN = 80
# Raised alongside navigate()'s default/max `limit` (see navigator.py's
# _MAX_LIMIT) so a full page of 50-200 condensed rows renders without
# hitting the hard-truncation fallback below.
_MAX_RESPONSE_BYTES = 25_000
# Cap on ids named in one read hint. Matches `build_candidates`' max_candidates
# so both paths offer the model the same number of records to read at once.
_MAX_READ_HINT_IDS = 8
_TRUNCATION_LINE = "... (output truncated — use page= to continue)"
PREPARING = "This source is still being prepared, so nothing can be listed yet. Try again in a moment."
# A Slack channel hides its messages from browsing (hide_children); "(no children)" read as an empty channel.
SLACK_CHANNEL_HIDDEN = (
    "Slack messages are not listed under a channel. Find them with a search, "
    "or look one up by its Slack message link."
)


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


def _trunc(name: str, n: int = _MAX_NAME_LEN) -> str:
    if len(name) <= n:
        return name
    return name[: n - 1] + "…"


def _compact_date(epoch_ms: int | None) -> str | None:
    """`YYYY-MM-DD` for a source timestamp — date only (no time) to keep
    each row cheap in tokens; the full timestamp is already available via
    `fetch_record`/`Record.to_llm_context()` for whichever row the model
    reads next. None/0 (missing-timestamp sentinel — see
    `navigator._node_item_to_row`) renders nothing."""
    if not epoch_ms:
        return None
    return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _short(node_id: str, shortener: "RecordIdShortener | None") -> str:
    """Shorten `node_id` via `shortener` when one is supplied (TEMPORARY
    token-savings experiment — see `RecordIdShortener`), else pass through
    unchanged. Every id this renderer prints goes through this so the
    model only ever sees one id per record, no matter which tool call
    surfaced it first."""
    return shortener.get_or_create_short_id(node_id) if shortener is not None else node_id


def _read_hint(record_ids: list[str], shortener: "RecordIdShortener | None" = None) -> str:
    """The read step of find → navigate → read.

    `knowledgegraph__fetch_record` is registered as soon as one of these tools
    reports a Record ID (see `hooks/citations.py`), so naming it here is a
    call the model can actually make on its next turn.
    """
    ids = ", ".join(f'"{_short(rid, shortener)}"' for rid in record_ids)
    return f"knowledgegraph__fetch_record(record_ids=[{ids}]) to read the content"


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
    id_label = row.display_id_label.lower().replace(" ", "_")  # record_id or node_id
    parts = [f"[{row.node_type}/{row.sub_type or '?'}]", _trunc(row.name)]
    parts.append(f"| {id_label}={_short(row.id, shortener)}")
    if cite:
        parts.append(f"| cite={cite}")
    if row.level > 1:
        parts.append(f"| Level {row.level}")
    created_label = _compact_date(row.source_created_at)
    if created_label:
        parts.append(f"| {'uploaded' if row.upload_dated else 'created'}: {created_label}")
    modified_label = _compact_date(row.source_modified_at)
    if modified_label and modified_label != created_label and not row.upload_dated:
        parts.append(f"| modified: {modified_label}")
    if row.detail:
        parts.append(f"| {row.detail}")
    if row.web_url:
        parts.append(f"| url={row.web_url}")
    if row.context_summary:
        parts.append(f"| {row.context_summary}")
    if row.has_children:
        parts.append("| has children")
    return "  " * indent + "- " + " ".join(parts)


# ---------------------------------------------------------------------------
# navigate() output
# ---------------------------------------------------------------------------


def _name_line(block_lines: list[str]) -> int:
    """Index of a `Record.to_llm_context()` block's `Name:` line, which follows
    its `Record ID:` line: a node counts as shown once both were emitted."""
    return min(1, len(block_lines) - 1)


def _cap(lines: list[str], owners: list[tuple[int, str]], *, strip: bool = False) -> tuple[str, list[str]]:
    """Join `lines`, cut at `_MAX_RESPONSE_BYTES`, and list the ids whose own
    line (`owners`: line index, id) was emitted whole, in emission order.

    Taken from the structure rather than parsed back out of the text, so a
    name or summary that spells out another node's id cannot count for it.
    """
    joined = "\n".join(lines)
    text = joined.strip() if strip else joined
    lead = len(joined.encode("utf-8")) - len(joined.lstrip().encode("utf-8")) if strip else 0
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
) -> tuple[str, list[str]]:
    """Render a NavigationView to the flat-text format the agent sees, plus
    the ids of the nodes whose own line made it past the byte cap, in the
    order they were emitted (the viewed node first).

    page > 1 omits header / breadcrumbs / related to save tokens.
    Record nodes print their full `Record.to_llm_context()` block and a
    `Next:` hint for reading their content, so a walk down a hierarchy ends
    somewhere the model can act on rather than at a bare id.
    Response is byte-capped at _MAX_RESPONSE_BYTES.

    `shortener` (TEMPORARY token-savings experiment — see
    `RecordIdShortener`) replaces every id this function prints with a
    short `R<n>` label; `context_block` (pre-rendered `Record ID: <id>`
    text) is shortened via its regex-based text path instead.

    `cite_refs` (Record ID -> Citation ID) marks the records an answer may
    cite for what this listing states about them.
    """
    cite_refs = cite_refs or {}
    lines: list[str] = []
    owners: list[tuple[int, str]] = []
    # A folder has no content of its own, so no read parses it whatever its status says.
    status = view.indexing_status
    if view.current and view.current.node_type == "folder" and is_not_indexed(status):
        status = "FOLDER"

    if page == 1:
        # Breadcrumbs line
        if view.breadcrumbs or view.current:
            crumb_parts = []
            for bc in view.breadcrumbs:
                crumb_parts.append(f"{bc.name} ({bc.node_type}, id={_short(bc.id, shortener)})")
            if view.current:
                crumb_parts.append(
                    f"{view.current.name} ({view.current.node_type}, id={_short(view.current.id, shortener)})"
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
                block_lines = context_block.split("\n")
                owners.append((len(lines) + _name_line(block_lines), cur.id))
                lines.extend(block_lines)
                if cur.id in cite_refs:
                    lines.append(f"Citation ID: {cite_refs[cur.id]}")
                if is_not_indexed(status):
                    lines.extend(not_indexed_note(status, name=cur.name, listing=True).split("\n"))
            else:
                lines.append(f"Node: {_trunc(cur.name)}")
                type_str = f"{cur.node_type}/{cur.sub_type}" if cur.sub_type else cur.node_type
                connector_str = f"Connector: {view.connector}" if view.connector else ""
                unindexed = is_not_indexed(view.indexing_status)
                indexed_str = (
                    f"Indexed: {view.indexing_status}"
                    if view.indexing_status and not unindexed else ""
                )
                meta = " | ".join(filter(None, [f"Type: {type_str}", connector_str, indexed_str]))
                if meta:
                    lines.append(meta)
                owners.append((len(lines), cur.id))
                lines.append(f"{cur.display_id_label}: {_short(cur.id, shortener)}")
                if view.web_url:
                    lines.append(f"URL: {view.web_url}")
                if cur.id in cite_refs:
                    lines.append(f"Citation ID: {cite_refs[cur.id]}")
                if unindexed:
                    # Same note as with a context block: it says whether the read
                    # hint below is offered.
                    lines.extend(not_indexed_note(status, name=cur.name, listing=True).split("\n"))

    # Children listing
    pag = view.pagination
    cited_rows = [cite_refs[row.id] for row in (*view.rows, *view.related) if row.id in cite_refs]
    if cited_rows:
        lines.append("\n" + CITE_NOTE.format(ref=cited_rows[0]))
    if view.rows:
        shown_start = (
            (pag.start_index or ((pag.page - 1) * pag.limit + 1 if pag.page else None))
            if pag and not view.rows_filtered else None
        )
        if shown_start:
            shown_end = shown_start + len(view.rows) - 1
            total_label = f" of {'at least ' if pag.total_capped else ''}{pag.total}" if pag.total > 0 else ""
            lines.append(f"\nChildren {shown_start}-{shown_end}{total_label}:")
        else:
            lines.append("\nChildren:")
        for row in view.rows:
            owners.append((len(lines), row.id))
            lines.append(_row_line(row, shortener, cite=cite_refs.get(row.id)))
    elif view.preparing:
        lines.append(f"\n({PREPARING})")
    elif view.rows_filtered and pag and pag.has_next:
        lines.append("\n(no matching children on this page; later pages may hold matches)")
    elif view.current and view.current.node_type == "recordGroup" and view.current.sub_type == "SLACK_CHANNEL":
        lines.append(f"\n({SLACK_CHANNEL_HIDDEN})")
    elif view.current:
        lines.append("\n(no children)")
    else:
        lines.append("\n(no items at root — no connected apps or no access)")

    # Related (page 1 only)
    if page == 1 and view.related:
        lines.append("\nRelated:")
        for row in view.related:
            owners.append((len(lines), row.id))
            lines.append(_row_line(row, shortener, cite=cite_refs.get(row.id)))

    # Next-step hints
    hints: list[str] = []
    # Name the child rows, not just `view.current`: the children are what the
    # caller navigated here to discover, and this listing gives their ids and
    # metadata but nothing they say. Hinting at `view.current` alone let a walk
    # down a hierarchy accumulate ids and never read any content. Every id here
    # is already fetchable — `_record_ids_in_view` remembered it. `view.current`
    # is page 1 only (same record on every page); rows go on every page, since
    # each page shows different ones.
    readable: list[str] = []
    if (
        page == 1 and view.current and view.current.is_record and view.current.id
        # Nothing to read yet, unless a read parses it now; the header already says why.
        and (not is_not_indexed(status) or is_readable_on_request(status))
    ):
        readable.append(view.current.id)
    for row in view.rows:
        if row.is_record and row.id and row.id not in readable:
            readable.append(row.id)
    if readable:
        hints.append(_read_hint(readable[:_MAX_READ_HINT_IDS], shortener))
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
        at = f'node_id="{_short(view.current.id, shortener)}", ' if view.current else ""
        more = f'cursor="{pag.next_cursor}"' if pag.next_cursor else f"page={pag.page + 1}"
        hints.append(f"navigate({at}{more}) for more" + (" (later pages may hold matches)" if view.rows_filtered else ""))
    # Only a numbered page can name the one before it: a page reached by cursor has no number and no cursor back.
    if pag and pag.has_prev and view.current and pag.page and pag.page > 2:
        hints.append(
            f'navigate(node_id="{_short(view.current.id, shortener)}", page={pag.page - 1}) to go back'
        )
    if hints:
        lines.append("\nNext: " + " | ".join(hints))

    return _cap(lines, owners)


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
            lines.append(f"URL: {m.web_url}")
    if cite:
        lines.append(f"Citation ID: {cite}")
    next_hint = f'Next: navigate(node_id="{_short(m.id, shortener)}") to list children and linked records'
    if is_not_indexed(m.indexing_status):
        lines.append(not_indexed_note(m.indexing_status, name=m.name, listing=True))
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
    text, emitted = _cap(lines, owners, strip=True)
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
