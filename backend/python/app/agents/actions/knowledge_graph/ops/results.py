"""Pieces of a knowledge-search tool result, shared by every tool that returns one."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.agents.actions.util.tool_summaries import (
    as_text,
    bullet_list,
    parse_json_maybe,
)
from app.models.entities import RecordType
from app.utils.chat_helpers import image_dict_to_part
from app.utils.citations import LISTED_FACTS_KEY

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.agent_loop_lib.core.messages import Part
    from app.agent_loop_lib.core.types import ToolResult

# Record types whose sub-items (or linked records) search can never surface —
# it returns matching blocks, not a record's children — so a hit on one is
# exactly when `knowledgegraph.navigate()` adds something search cannot.
_HIERARCHICAL_RECORD_TYPES = frozenset({
    RecordType.TICKET.value,
    RecordType.PROJECT.value,
    RecordType.CONFLUENCE_PAGE.value,
    RecordType.SHAREPOINT_LIST.value,
    RecordType.SHAREPOINT_DOCUMENT_LIBRARY.value,
})
NAVIGATE_TIP = (
    "\n\nTip: these are content excerpts. To see a record's sub-items (epic to "
    "stories to sub-tasks, page to child pages) or its linked records, call "
    'knowledgegraph.navigate(node_id="<Record ID>") — it returns structure and '
    "Record IDs, not content, so reading what any of those records SAY is "
    "still a fetch."
)


def _block_accumulation_key(entry: dict[str, Any]) -> str | None:
    """Stable dedup key for a retrieval block; None when key parts are missing."""
    virtual_record_id = entry.get("virtual_record_id")
    block_index = entry.get("block_index")
    if virtual_record_id is None or block_index is None:
        return None
    return f"{virtual_record_id}_{block_index}"


def dedupe_append_final_results(
    existing: list[dict[str, Any]],
    new_blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Append ``new_blocks``, skipping duplicates by (virtual_record_id, block_index).

    Accumulated state of the wrong shape is dropped rather than failing every
    reader of it after this.
    """
    appended = [entry for entry in existing if isinstance(entry, dict)] if isinstance(existing, list) else []
    seen_keys = {
        key
        for entry in appended
        if (key := _block_accumulation_key(entry)) is not None
    }
    for entry in new_blocks:
        key = _block_accumulation_key(entry)
        if key is None or key not in seen_keys:
            if key is not None:
                seen_keys.add(key)
            appended.append(entry)
    return appended


def _tool_record_key(record: Any) -> tuple[str, str] | None:  # noqa: ANN401
    """A shown record's stable identity: its id (``id``, else the graph ``_key``) with its content id (``virtual_record_id``)
    where it has one. Both, since records with the same id can hold different content (each stored part of a file is read
    as the file's record) and records with different ids can share stored content. Never ``_id``: the records built for the
    model (``get_record``) do not carry it."""
    if not isinstance(record, dict):
        return None
    record_id, content_id = record.get("id") or record.get("_key"), record.get("virtual_record_id")
    return (str(record_id or ""), str(content_id or "")) if record_id or content_id else None


def tool_record_slot(record: Any) -> tuple[bool, str, str] | None:  # noqa: ANN401
    """Where ``record`` sits in ``tool_records``: its identity, a listing's row (``LISTED_FACTS_KEY``) apart from the record
    it lists, since the row quotes what a listing said, not the record's content. ``None``: it has no identity."""
    key = _tool_record_key(record)
    return None if key is None else (LISTED_FACTS_KEY in record, *key)


def join_listed_facts(earlier: str, later: str) -> str:
    """What two listings said about one record, each fact once, the earlier listing's first."""
    parts = [part for facts in (earlier, later) for part in (facts or "").split(" · ") if part]
    return " · ".join(dict.fromkeys(parts))


def _with_earlier_facts(earlier: Any, row: Any) -> Any:  # noqa: ANN401
    """A listing's ``row`` quoting the ``earlier`` row's facts too: a citation of either listing keeps its URL and resolves to
    this one row. ``row`` itself when that changes nothing."""
    if not isinstance(earlier, dict) or not earlier.get(LISTED_FACTS_KEY):
        return row
    joined = join_listed_facts(earlier[LISTED_FACTS_KEY], row.get(LISTED_FACTS_KEY) or "")
    return row if joined == row.get(LISTED_FACTS_KEY) else {**row, LISTED_FACTS_KEY: joined}


def dedupe_append_tool_records(existing: Any, shown: list[Any]) -> list[Any]:  # noqa: ANN401
    """The run's ``tool_records`` after ``shown`` (the records the model was just shown), newest-shown last.

    A record shown again replaces its earlier copy, at the end. A listing's row listed again (``tool_record_slot``) replaces
    the earlier row too, quoting what both listings said. A record with no identity is appended. Accumulated state of the
    wrong shape starts over, as ``dedupe_append_final_results`` does. The citation journal restores ``tool_records`` with
    this merge too.
    """
    held = existing if isinstance(existing, list) else []
    rows = {slot: r for r in held if (slot := tool_record_slot(r)) is not None and slot[0]}
    new: dict[tuple[bool, str, str], Any] = {}
    unkeyed: list[Any] = []
    for record in shown:
        slot = tool_record_slot(record)
        if slot is None:
            unkeyed.append(record)
            continue
        earlier = new.pop(slot, rows.get(slot))
        new[slot] = _with_earlier_facts(earlier, record) if slot[0] else record
    kept = [r for r in held if tool_record_slot(r) not in new]
    return [*kept, *new.values(), *unkeyed]


def compose_result_tail(
    virtual_record_id_to_result: Mapping[str, Any], candidate_suffix: str,
) -> str:
    """Trailing guidance for a search result, in the order the model should read it.

    The navigate tip must come BEFORE the candidate list, never after. It names
    a different tool, so in the last position it reads as the answer to "how do
    I get more?" and beats the fetch call-to-action on exactly the records where
    both apply — tickets and Confluence pages.
    """
    has_hierarchy = any(
        isinstance(rec, dict) and rec.get("record_type") in _HIERARCHICAL_RECORD_TYPES
        for rec in virtual_record_id_to_result.values()
    )
    return (NAVIGATE_TIP if has_hierarchy else "") + candidate_suffix


def tool_output(
    text: str, images: list[dict[str, Any]], state: Mapping[str, Any] | dict[str, Any],
) -> str | list[Part]:
    """The tool's return value: plain text, or text plus images for a multimodal model.

    Transports that cannot carry images inside a tool result move them to a
    user message after the results (``agent_loop_lib/transport/tool_images.py``).
    """
    if not images or not state.get("is_multimodal_llm"):
        return text
    from app.agent_loop_lib.core.messages import TextPart

    image_parts = [part for image in images if (part := image_dict_to_part(image)) is not None]
    return [TextPart(text=text), *image_parts]


def result_text(content: object) -> str | None:
    """The text of a tool result, whether a string or text and image parts."""
    if isinstance(content, list):
        texts = [
            text for part in content
            if isinstance(text := getattr(part, "text", None), str)
        ]
        return "\n".join(texts) if texts else None
    return as_text(content)


_RESULT_HEADER_RE = re.compile(r"^Top (\d+) blocks? from (\d+) records?", re.IGNORECASE | re.MULTILINE)
_RECORD_NAME_RE = re.compile(r"^Name\s*:\s*(.+)$", re.MULTILINE)


def search_result_summary(args: dict[str, Any], result: ToolResult) -> str | None:
    """One-line activity summary of a search result, plus the record names it showed."""
    text = result_text(result.content)
    if not text:
        return None
    parsed = parse_json_maybe(text)
    if isinstance(parsed, dict) and parsed.get("status") == "error":
        return f"Search failed: {parsed.get('message') or 'Unknown error'}"
    if isinstance(parsed, dict) and (
        parsed.get("result_count") == 0
        or (isinstance(parsed.get("results"), list) and not parsed["results"])
    ):
        return str(parsed.get("message") or "No results found")

    match = _RESULT_HEADER_RE.search(text)
    if not match:
        return None
    blocks, records = match.group(1), match.group(2)
    header = (
        f"Retrieved {blocks} block{'s' if blocks != '1' else ''} "
        f"from {records} record{'s' if records != '1' else ''}"
    )
    names = [name.strip() for name in _RECORD_NAME_RE.findall(text) if name.strip()]
    return header + "\n" + bullet_list(names) if names else header
