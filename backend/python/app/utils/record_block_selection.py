"""Which blocks of an over-budget record the model should actually get.

A record that does not fit has to lose something. Losing the tail — "the first
N blocks that fit" — is the worst possible choice for the questions this tool
exists to answer: "does this contract mention indemnity", "what are the risks
in this report". The answer is rarely on page one, and a positional window
gives no signal that it was missed.

So when a record exceeds the remaining budget, its blocks are ranked against
what the model is looking for, each hit is widened by its neighbours, and the
selection is rendered in document order with explicit gaps. Sequential reading
is still available: `start_block` walks a record straight through.

Nothing here is new machinery. `RetrievalService.search_with_filters` already
scopes a semantic search to specific `virtualRecordId`s **and runs its own
permission check**, and `virtualRecordId` is an indexed keyword field in every
vector backend. This module only asks it the right question and turns the
answer into a set of block indices.

Failure is never fatal: no retrieval service, an empty result, or an exception
all return `None`, and the caller falls back to the positional window. A search
hiccup must not turn into a failed fetch.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.utils.block_headings import is_heading_block

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.utils.render_budget import RenderBudget

logger = logging.getLogger(__name__)

# Blocks either side of a hit that come along with it. A matched passage whose
# neighbours are missing reads as a fragment: the sentence that defines the
# term, or the row the total belongs to, is usually adjacent. The search path
# widens hits the same way (`expand_neighbours` in `modules/retrieval/context`).
NEIGHBOUR_SPAN = 1

# How many ranked hits to ask for. Generous, because the budget — not this
# number — decides how many survive; asking for too few is what would lose a
# relevant block.
DEFAULT_HIT_LIMIT = 60

# A record read from its start keeps its opening blocks whatever the ranking
# says: the lead paragraph and leading key-value rows are short, dense, and the
# first place a reader checks. Bounded so relevance still gets most of the room.
OPENING_SHARE = 0.15
OPENING_MAX_CHARS = 8_000

# Rough cost of a block whose text cannot be measured (an image, a group whose
# content is assembled at render time). Deliberately not zero: assuming free
# is how a selection overruns its budget.
_UNKNOWN_BLOCK_CHARS = 400

# What the renderer wraps around each block ("[ref12] …\n\n") and around each
# record (the `<record>` header before `context_metadata`). Counted so a plan
# made from estimates does not overrun what the render then charges.
BLOCK_RENDER_OVERHEAD = 12
_SLIDE_LINE_CHARS = len("Slide 999:\n")
_RECORD_FRAME_OVERHEAD = 64


def estimate_block_chars(block: dict[str, Any]) -> int:
    """Roughly how many characters this block will render to.

    An estimate, not a measurement: the renderer adds markers and headers this
    cannot know about. It only has to be good enough to decide what fits.
    """
    data = block.get("data")
    if isinstance(data, str):
        return len(data)
    if isinstance(data, dict):
        for key in ("row_natural_language_text", "text", "description"):
            value = data.get(key)
            if isinstance(value, str) and value:
                return len(value)
        # An image block's `uri` is base64 that never reaches the text.
        return _UNKNOWN_BLOCK_CHARS
    return _UNKNOWN_BLOCK_CHARS


def _render_cost(block: dict[str, Any]) -> int:
    """A block's estimated size as rendered, its label included, and the line naming its slide when it could start one."""
    starts_slide = block.get("type") != "table_row" and (block.get("citation_metadata") or {}).get("slide_number")
    return estimate_block_chars(block) + BLOCK_RENDER_OVERHEAD + (_SLIDE_LINE_CHARS if starts_slide else 0)


def estimate_record_chars(record: dict[str, Any]) -> int:
    """Rough rendered size of a whole record, used to decide whether selection
    is needed at all. Cheap: no rendering, no I/O."""
    containers = record.get("block_containers") or {}
    blocks = containers.get("blocks", []) if isinstance(containers, dict) else []
    return sum(
        estimate_block_chars(b)
        for b in blocks
        if isinstance(b, dict) and b.get("parent_block_index") is None
    )


def estimate_render_chars(record: dict[str, Any], start_block: int = 0) -> int:
    """Rough size of the fetch result this record would produce when read from
    `start_block`, framing included. What a multi-record fetch plans with."""
    containers = record.get("block_containers") or {}
    blocks = containers.get("blocks", []) if isinstance(containers, dict) else []
    return estimate_frame_chars(record) + sum(
        _render_cost(b)
        for b in blocks
        if isinstance(b, dict)
        and b.get("parent_block_index") is None
        and b.get("index", 0) >= start_block
    )


def estimate_frame_chars(record: dict[str, Any], *, selection: bool = False) -> int:
    """What a record's render spends outside its blocks: the header carrying
    its metadata, and room held for the hint and closing tag."""
    # Imported here: chat_helpers imports this module.
    from app.utils.chat_helpers import record_header_metadata

    return (
        _RECORD_FRAME_OVERHEAD
        + len(record_header_metadata(record))
        + record_trailer_reserve(record, selection=selection)
    )


def build_selection_query(user_query: str, reason: str) -> str:
    """What to rank the record's blocks against.

    Both halves matter. The user's question is the goal; the model's `reason`
    is what it believes it needs from *this* record, which is often narrower
    ("check the indemnity clause"). Until now `reason` was only ever logged.
    """
    parts = [p.strip() for p in (user_query, reason) if p and p.strip()]
    # Deduplicate: the model frequently echoes the question back as its reason.
    seen: set[str] = set()
    unique = [p for p in parts if not (p.lower() in seen or seen.add(p.lower()))]
    return " ".join(unique)


def _block_indices(record: dict[str, Any]) -> list[int]:
    containers = record.get("block_containers") or {}
    blocks = containers.get("blocks", []) if isinstance(containers, dict) else []
    return sorted(
        b.get("index", 0)
        for b in blocks
        if isinstance(b, dict) and b.get("parent_block_index") is None
    )


def block_positions(blocks: list[dict[str, Any]]) -> dict[str, int]:
    """Position of each block by id; build it once per record, not per hit."""
    return {block.get("id"): i for i, block in enumerate(blocks)}


def grouped_row_indexes(meta: dict[str, Any], positions: dict[str, int], index: int) -> list[int]:
    """Positions of the table rows one point stands for.

    A point built from several rows lists their block ids in ``rowBlockIds`` and
    carries the first row's index; any other point is its own single row. Ids no
    longer in the record (a row since removed) are dropped.
    """
    ids = meta.get("rowBlockIds")
    if not ids:
        return [index]
    return sorted(positions[i] for i in ids if i in positions) or [index]


def _hits_from_search(
    response: object, virtual_record_id: str, blocks: list[dict[str, Any]] | None = None,
) -> list[int]:
    """Block indices from a search response, best first.

    A grouped-row point yields every row it lists; without ``blocks`` it can
    only yield its first row. With ``blocks`` a point is placed by its
    ``blockId``; its stored ``blockIndex`` is used only without them, or for a
    point that has no id.

    Results without a position are skipped rather than guessed at: a wrong
    index would pull an unrelated block into the selection.
    """
    if not isinstance(response, dict):
        return []
    ordered: list[int] = []
    positions = block_positions(blocks or [])
    for result in response.get("searchResults") or []:
        if not isinstance(result, dict):
            continue
        metadata = result.get("metadata") or {}
        if metadata.get("virtualRecordId") not in (None, virtual_record_id):
            continue
        index = metadata.get("blockIndex")
        block_id = metadata.get("blockId")
        if blocks is not None and block_id:
            # A reconciled update keeps an unchanged block's point, and the position it stores can be from an
            # earlier revision: the id says which block it is. A block no longer in the record has no position.
            index = positions.get(block_id)
            if index is None:  # the first row of a grouped-row point is gone: the rows it still has place it
                surviving = [positions[i] for i in metadata.get("rowBlockIds") or [] if i in positions]
                index = min(surviving, default=None)
        if not isinstance(index, int):
            continue
        for row in grouped_row_indexes(metadata, positions, index):
            if row not in ordered:
                ordered.append(row)
    return ordered


def _widen(hits: list[int], available: list[int], span: int) -> list[list[int]]:
    """Each hit paired with its neighbours, still in hit order.

    Returns groups rather than a flat set so the caller can admit a hit *with*
    its context or not at all — half a neighbourhood is what makes a passage
    unreadable.
    """
    known = set(available)
    groups: list[list[int]] = []
    for hit in hits:
        group = [i for i in range(hit - span, hit + span + 1) if i in known]
        if group:
            groups.append(group)
    return groups


async def select_relevant_blocks(
    *,
    record: dict[str, Any],
    virtual_record_id: str | None,
    query: str,
    retrieval_service: Any,  # noqa: ANN401
    user_id: str,
    org_id: str,
    budget: "RenderBudget",
    reserve: int = 0,
    hit_limit: int = DEFAULT_HIT_LIMIT,
    neighbour_span: int = NEIGHBOUR_SPAN,
    first: Sequence[int] = (),
    opening_share: float = OPENING_SHARE,
    headings_after_hits: bool = False,
) -> set[int] | None:
    """Block indices worth rendering for `query`, or None to fall back.

    `None` means "no opinion" — the caller should render positionally. It is
    returned for every failure mode as well as for a record small enough not to
    need selecting.
    """
    if not (virtual_record_id and query.strip() and retrieval_service and user_id and org_id):
        return None

    available = _block_indices(record)
    if not available:
        return None

    try:
        response = await retrieval_service.search_with_filters(
            queries=[query],
            user_id=user_id,
            org_id=org_id,
            limit=hit_limit,
            virtual_record_ids_from_tool=[virtual_record_id],
        )
    except Exception:
        logger.warning(
            "Block selection search failed for %s; falling back to a positional window",
            virtual_record_id, exc_info=True,
        )
        return None

    hits = _hits_from_search(
        response, virtual_record_id, (record.get("block_containers") or {}).get("blocks", []),
    )
    # Blocks the caller already knows matter (the passages shown this turn) rank ahead of the search's hits.
    known = set(available)
    hits = [*dict.fromkeys(i for i in first if i in known), *(i for i in hits if i not in set(first))]
    if not hits:
        logger.debug("No ranked blocks for %s; falling back to a positional window", virtual_record_id)
        return None

    by_index = {
        b.get("index", 0): b
        for b in (record.get("block_containers") or {}).get("blocks", [])
        if isinstance(b, dict)
    }

    # `reserve` is what the render spends outside the blocks (header, hints).
    room = max(0, budget.chars_remaining - reserve)
    selected, spent = _opening_blocks(
        available, by_index, room=min(int(room * opening_share), OPENING_MAX_CHARS),
    )

    # Admit whole neighbourhoods, best first, until the next one would not fit.
    # A region not touching what is already selected also costs the gap marker
    # the render puts in front of it.
    for group in _widen(hits, available, neighbour_span):
        fresh = [i for i in group if i not in selected]
        if not fresh:
            continue
        cost = sum(_render_cost(by_index.get(i, {})) for i in fresh)
        if not any((i - 1) in selected or (i + 1) in selected for i in fresh):
            cost += GAP_MARKER_CHARS
        if spent + cost > room:
            break
        selected.update(fresh)
        spent += cost

    if not selected.intersection(hits):
        # Even the best neighbourhood does not fit; let the positional path
        # render what it can rather than returning an empty record.
        return None

    headings: set[int] = set()
    if headings_after_hits:
        # The headings that fit next, so the model sees how the record is laid out around what it reads. They are
        # kept apart until the end: the growth below widens what matched, never the headings.
        for index in available:
            block = by_index.get(index, {})
            if index in selected or not _is_heading(block):
                continue
            cost = _render_cost(block) + (0 if {index - 1, index + 1} & selected else GAP_MARKER_CHARS)
            if spent + cost <= room:
                headings.add(index)
                spent += cost

    # Relevance decides what comes *first*, not how much comes at all. The
    # ranking returns a fixed number of hits, so without this the render was
    # capped at roughly `hit_limit × (2·span + 1)` blocks however much room
    # was left -- a 60-hit ranking used barely half of a 128k allowance and
    # dropped the rest of the document for no reason.
    #
    # The selected regions grow outward a block at a time, so the extra room
    # goes to the passages around what matched rather than to an arbitrary
    # slice elsewhere.
    spent = _grow_selection(selected, available, by_index, room=room, spent=spent)
    return selected | headings


def _is_heading(block: dict[str, Any]) -> bool:
    """A heading as records store it: its own type, sub-type or level, or a text block written as a markdown heading."""
    if block.get("type") == "heading" or is_heading_block(block):
        return True
    data = block.get("data")
    return block.get("type") == "text" and isinstance(data, str) and data.lstrip().startswith("#")


def _opening_blocks(
    available: list[int], by_index: dict[int, dict[str, Any]], *, room: int,
) -> tuple[set[int], int]:
    """The record's leading blocks, in order, up to `room` characters.

    Stops at the first block that does not fit rather than skipping it, so the
    opening stays contiguous.
    """
    selected: set[int] = set()
    spent = 0
    for index in available:
        cost = _render_cost(by_index.get(index, {}))
        if spent + cost > room:
            break
        selected.add(index)
        spent += cost
    return selected, spent


def _grow_selection(
    selected: set[int],
    available: list[int],
    by_index: dict[int, dict[str, Any]],
    *,
    room: int,
    spent: int,
) -> int:
    """Widen the selected regions until the allowance is used up.

    Grows symmetrically around what is already selected rather than appending
    a distant slice: a passage reads correctly when what surrounds it comes
    with it. Returns the characters spent.
    """
    known = set(available)
    while spent < room:
        frontier = sorted(
            index for index in known
            if index not in selected and ((index - 1) in selected or (index + 1) in selected)
        )
        if not frontier:
            break
        progressed = False
        for index in frontier:
            cost = _render_cost(by_index.get(index, {}))
            if spent + cost > room:
                continue
            selected.add(index)
            spent += cost
            progressed = True
        if not progressed:
            break
    return spent


@dataclass(frozen=True)
class ReadHints:
    """How the hints a render leaves behind tell its reader to fetch more.

    The assistant reads with `knowledgegraph__fetch_record`, which takes a list
    of records; a caller of the record-content API passes `startBlock` back
    to the same endpoint and has no such tool. A hint naming a call the reader
    cannot make is no hint at all, so the phrasing goes with the reader.

    `again` continues the record being read (`{start}`); `named` names it too
    (`{label}`), for results that may carry several records.
    """

    again: str
    named: str
    # Appended to the in-order continuation hint.
    continuing: str = ""
    in_order: str = "start_block=0"
    # How to read the Slack thread a record's messages started (`slack_replies`).
    # No tool is named: the assistant has its thread tool only with Slack knowledge.
    thread: str = "fetch the whole Slack thread for this record"
    # How to reach the mails before and after a mail (`record_header_metadata`).
    mail_thread: str = "call knowledgegraph__navigate with this Record ID as node_id"

    def again_from(self, start: int) -> str:
        return self.again.format(start=start)

    def named_from(self, label: str, start: int) -> str:
        return self.named.format(label=label, start=start)


# The assistant's own fetch tool. The default everywhere, so its hints read
# exactly as they always have.
FETCH_RECORD_HINTS = ReadHints(
    again="call knowledgegraph__fetch_record again with start_block={start}",
    named='call knowledgegraph__fetch_record with record_ids=["{label}"] and start_block={start}',
    continuing=" — one record at a time when continuing",
)

# The record-content API. Kept shorter than the fetch tool's phrasing, so a
# room reserved for those hints (`GAP_MARKER_CHARS`, `record_trailer_reserve`,
# the header `estimate_frame_chars` measures) always holds these.
API_READ_HINTS = ReadHints(
    again="request this record again with startBlock={start}",
    named="request record {label} again with startBlock={start}",
    in_order="startBlock=0",
    thread="request this record again with mode=thread",
    mail_thread="request this record again with mode=thread",
)


def describe_gaps(
    selected: set[int], available: list[int], hints: ReadHints = FETCH_RECORD_HINTS,
) -> dict[int, str]:
    """Marker text keyed by the selected block index it precedes.

    The model has to know the document it is reading is not contiguous —
    otherwise "the report never mentions X" is a conclusion drawn from a
    filtered view it did not know was filtered.
    """
    markers: dict[int, str] = {}
    previous: int | None = None
    for index in available:
        if index not in selected:
            continue
        if previous is not None and index > previous + 1:
            markers[index] = _gap_text(previous + 1, index - 1, hints)
        previous = index
    first = next((i for i in available if i in selected), None)
    if first is not None and first > available[0]:
        markers[first] = _gap_text(available[0], first - 1, hints)
    return markers


def _gap_text(start: int, end: int, hints: ReadHints = FETCH_RECORD_HINTS) -> str:
    """What a skipped range says for itself.

    Names the range so the model can ask for it: a gap it cannot address is
    just an admission that something is missing.
    """
    missing = end - start + 1
    return (
        f"\n[… {missing} block{'s' if missing != 1 else ''} ({start}–{end}) not shown — "
        f"this record is too large to return in one read. To read this part, "
        f"{hints.again_from(start)} …]\n\n"
    )


RECORD_CLOSE = "\n</record>\n"


def continuation_hint(
    label: str, start: int, end: int, total: int, next_start: int,
    hints: ReadHints = FETCH_RECORD_HINTS,
) -> str:
    """Where a record read in order stopped, and the offset that continues it.
    It names its record: a result carrying several records cannot be continued
    from an anonymous "start_block=138"."""
    return (
        f"\n[Record {label}: showing blocks {start}–{end} of "
        f"approximately {total} renderable blocks. To read on, "
        f"{hints.named_from(label, next_start)}{hints.continuing}.]\n"
    )


def selection_hint(
    label: str, shown: int, total: int, resume: int | None = None,
    hints: ReadHints = FETCH_RECORD_HINTS,
) -> str:
    """A selection is not a window: the blocks shown are not contiguous, so a
    "next slice" offset would be the wrong instruction. `resume` is where a
    selection that ran out of room stopped, which reads on in order."""
    if resume is not None:
        return (
            f"\n[Record {label}: showed the {shown} block(s) most relevant "
            f"to the question, of {total}; the rest of the selection did not fit. "
            f"To read on from block {resume}, {hints.named_from(label, resume)}; "
            f"to read it in order instead, use {hints.in_order}.]\n"
        )
    return (
        f"\n[Record {label}: showed the {shown} block(s) most relevant "
        f"to the question, of {total}. To read it in order "
        f"instead, {hints.named_from(label, 0)}.]\n"
    )


def no_fit_hint(label: str, next_start: int, hints: ReadHints = FETCH_RECORD_HINTS) -> str:
    """A record that got no room in a multi-record result, and how to read it."""
    call = hints.named_from(label, next_start)
    return (
        f"\n[Record {label}: no blocks fit in this result. "
        f"{call[:1].upper()}{call[1:]} to read it on its own.]\n"
    )


def record_trailer_reserve(
    record: dict[str, Any], *, selection: bool = False, hints: ReadHints = FETCH_RECORD_HINTS,
) -> int:
    """The longest hint and closing tag a record's render can end with, so the
    render can hold room for them before it walks the blocks. Only a selection
    can end with the (longer) selection hint."""
    label = str(record.get("id") or record.get("virtual_record_id") or "")
    indices = _block_indices(record)
    widest = int("9" * len(str(len(indices) + max(indices, default=0) + 1)))
    longest = max(
        len(continuation_hint(label, widest, widest, widest, widest, hints)),
        len(selection_hint(label, widest, widest, widest, hints)) if selection else 0,
        len(no_fit_hint(label, widest, hints)),
    )
    return longest + len(RECORD_CLOSE)


# A gap marker's length barely varies with the range it names; this is the
# longest it gets for records under 100,000 blocks.
GAP_MARKER_CHARS = len(_gap_text(10_000, 10_999))


__all__ = [
    "API_READ_HINTS",
    "BLOCK_RENDER_OVERHEAD",
    "DEFAULT_HIT_LIMIT",
    "FETCH_RECORD_HINTS",
    "GAP_MARKER_CHARS",
    "NEIGHBOUR_SPAN",
    "OPENING_MAX_CHARS",
    "OPENING_SHARE",
    "RECORD_CLOSE",
    "ReadHints",
    "build_selection_query",
    "continuation_hint",
    "describe_gaps",
    "estimate_block_chars",
    "estimate_frame_chars",
    "estimate_record_chars",
    "estimate_render_chars",
    "no_fit_hint",
    "record_trailer_reserve",
    "select_relevant_blocks",
    "selection_hint",
]
