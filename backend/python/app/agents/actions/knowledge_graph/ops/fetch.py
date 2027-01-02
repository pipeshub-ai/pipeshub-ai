"""Knowledge graph fetch_record operation.

The execution body for ``knowledgegraph__fetch_record``. The tool itself is
``_FetchFullRecordTool`` in ``hooks/citations.py``, which owns registration,
the dynamic grant, and where the returned ref mapper gets stashed; this module
owns what a fetch actually does. Keeping the two apart is what lets the tool be
built fresh per call from live ``tool_state`` without duplicating the body.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import re
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.scope import (
    askers_own_uploads,
    ids_by_turn_dates,
    ids_by_turn_filters,
    ids_outside_scope,
    ids_refused_by_turn_filters,
    turn_dates_of,
    turn_filter_name,
)
from app.agents.actions.knowledge_graph.ops.turn_people import (
    gate_once_per_call,
    ids_by_turn_people,
    turn_people_clauses,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.selection_scope import (
    connection_sources_of,
    unavailable_message,
)
from app.utils.error_class import log_failure
from harness_core.deadline import extra_s

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.agent_loop_lib.tools.base import ToolOutput
    from app.agents.agent_loop.context import AgentContext
    from app.utils.chat_helpers import RecordIdShortener

logger = logging.getLogger(__name__)

_DEFAULT_FULL_RECORD_MAX_BLOCKS = 200

FETCH_RECORD_TOOL_NAME = "knowledgegraph__fetch_record"

# The latest records shown whose access is read again before the reply for an unknown id lists some of them.
_KNOWN_RECORDS_CHECKED = 200
# The most a fetch waits for that check: the reply stands without the list.
_KNOWN_RECORDS_SECONDS = 2.0

DEFAULT_FETCH_REASON = "Fetching full record content for comprehensive answer"

# Records this request has shown by relevance. An explicit `start_block=0` on
# one of them is the model following the "read it in order" hint; on any other
# record it is the default some models send on every call.
FETCH_SELECTED_RECORDS_KEY = "fetch_selected_records"

# Below this, a record's share of a multi-record fetch holds a header and a
# sliver of text -- too little to read, enough to pass for "read". Such a
# record is named as unread instead.
_MIN_RECORD_SHARE_CHARS = 2_000

_MAX_ENTITIES_PER_RECORD = 20


async def _named_entity_note(context: "AgentContext", records: list[dict[str, Any]]) -> str:
    """Entities on the records this fetch reads. Omitted unless the request's
    policy has named entities."""
    # Imported here: the durable worker imports this module for its tool name
    # and must not load the retrieval stack the policy module pulls in.
    from app.agents.agent_loop.knowledge_graph_policy import knowledge_graph_policy_in

    tool_state = getattr(context, "tool_state", None) or {}
    graph = tool_state.get("graph_provider")
    if graph is None or not records or not knowledge_graph_policy_in(tool_state).named_entities:
        return ""
    record_ids = [str(record["id"]) for record in records if record.get("id")]

    async def _entities(record_id: str) -> list[dict[str, Any]] | None:
        try:
            return await graph.get_named_entities_for_record(record_id)
        except Exception:
            logger.warning("named entities unavailable for record %s", record_id, exc_info=True)
            return None

    found = await asyncio.gather(*(_entities(record_id) for record_id in record_ids))
    lines: list[str] = []
    for record_id, entities in zip(record_ids, found):
        shown = []
        for entity in (entities or [])[:_MAX_ENTITIES_PER_RECORD]:
            kind = entity.get("kind") or ""
            name = entity.get("name") or ""
            if kind and name:
                shown.append(f"{kind}:{name}")
        if shown:
            lines.append(f"Named entities on {record_id}: " + ", ".join(shown))
    if not lines:
        return ""
    return "\n" + "\n".join(lines) + "\n"


def _requested_max_blocks(raw: object) -> int | None:
    """The model's `max_blocks` as a positive int, or None. It is model input:
    a numeric string is accepted, anything else means "not set"."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value > 0 else None


def resolve_block_cap(requested_max: int | None) -> int:
    """Resolve the effective block cap for a fetch.

    Deliberately not widened from the model's context window: that reports 128k
    for unknown/local models, far too optimistic for a small LLM. The size of a
    fetch is bounded by `RenderBudget`'s character allowance instead — a block
    count cannot bound content when one block can be an entire table.
    """
    env_raw = os.getenv("PIPESHUB_FULL_RECORD_MAX_BLOCKS", "")
    try:
        env_cap = int(env_raw) if env_raw.strip() else _DEFAULT_FULL_RECORD_MAX_BLOCKS
        if env_cap <= 0:
            env_cap = _DEFAULT_FULL_RECORD_MAX_BLOCKS
    except ValueError:
        logger.warning(
            "Invalid PIPESHUB_FULL_RECORD_MAX_BLOCKS=%r, using %d",
            env_raw, _DEFAULT_FULL_RECORD_MAX_BLOCKS,
        )
        env_cap = _DEFAULT_FULL_RECORD_MAX_BLOCKS
    if requested_max is not None and requested_max > 0:
        return min(env_cap, requested_max)
    return env_cap


# What to tell the model about ids that produced nothing. Grouped by reason so
# "try again shortly" is not buried among ids that will never resolve.
_UNAVAILABLE_PHRASING = {
    "not_indexed_yet": "exists, but its content is not indexed yet",
    "content_being_prepared": "exists, and its content is being prepared — read it again a little later",
    "no_own_content": "exists, and has fields but no text of its own",
    "fields_did_not_fit": "exists, but its fields did not fit in this read, so it was not read — read it in a call of its own",
    "storage_error": "could not be read right now (storage error) — retrying may work",
    "not_available": "not available",
    "publication_answer_only": "published for answers only — use what search returned, it cannot be opened in full",
}

# A record the user can read that only the people or dates set on the turn leave out.
OUTSIDE_FILTERS = "outside_filters"


def outside_filters_note(which: str = "date or people filters") -> str:
    """What the model is told about records the turn's filters leave out; ``which`` names the filter."""
    return (
        f"These records are outside the {which} set on this conversation, so they are not used here. "
        f"Do not cite them; answer from records inside the {which}, or tell the user they fall outside it."
    )


OUTSIDE_FILTERS_NOTE = outside_filters_note()


def is_unread_answer(data: object) -> bool:
    """Whether a successful fetch's text is a typed answer that read nothing (``outside_filters``,
    ``index_not_ready``): a result for the model, never document text."""
    from app.utils.not_indexed import INDEX_NOT_READY

    if not isinstance(data, str) or not data.startswith("{"):
        return False
    try:
        body = json.loads(data)
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") in (OUTSIDE_FILTERS, INDEX_NOT_READY)


def _unavailable_note(
    not_available: list[str],
    reasons: dict[str, str],
    record_id_shortener: Any = None,  # noqa: ANN401
    not_indexed: dict[str, dict[str, Any]] | None = None,
    filter_name: str = "date or people filters",
) -> str:
    """A per-id explanation, or an empty string when every id resolved. ``filter_name`` names the turn's filter
    that left a record out (``scope.turn_filter_name``).

    A record that exists but has no indexed content gets its own block (its
    metadata and status) when the resolver described it: told only "not
    available", a model concludes the record does not exist.
    """
    if not not_available:
        return ""

    from app.utils.not_indexed import not_indexed_note

    not_indexed = not_indexed or {}
    grouped: dict[str, list[str]] = {}
    described: list[str] = []
    for record_id in not_available:
        reason = reasons.get(record_id, "not_available")
        if reason in ("not_indexed_yet", "content_being_prepared", "no_own_content") and record_id in not_indexed:
            entry = not_indexed[record_id]
            block = entry.get("context") or f"Record ID: {record_id}"
            if record_id_shortener is not None:
                block = record_id_shortener.shorten_record_ids_in_text(block)
            note = not_indexed_note(
                entry.get("status"), preparing=entry.get("preparing"), name=entry.get("name"), waited=entry.get("waited"),
            )
            described.append(f"{block}\n{note}")
            continue
        # `shorten_if_known` never mints a label for an id the model has not
        # already seen -- an invented "R7" would be worse than the raw id.
        label = (
            record_id_shortener.shorten_if_known(record_id)
            if record_id_shortener is not None else record_id
        )
        grouped.setdefault(reason, []).append(label)

    lines = []
    for reason, ids in grouped.items():
        ids_str = ", ".join(f"'{rid}'" for rid in ids)
        phrase = (
            f"outside the {filter_name} set on this conversation — do not cite it"
            if reason == OUTSIDE_FILTERS else _UNAVAILABLE_PHRASING.get(reason, "not available")
        )
        lines.append(f"{ids_str}: {phrase}")
    note = "\n\nNote: " + "; ".join(lines) if lines else ""
    return note + "".join(f"\n\n{block}" for block in described)


def _fields_within(
    render: Callable[[dict[str, str]], str], not_available: list[str], reasons: dict[str, str], fits: Callable[[str], bool],
    *, at_least: int,
) -> str:
    """``render``'s note with as many records described by their fields as ``fits`` allows, ``at_least`` as said. The
    others are named as not read, never as read or as missing."""
    reasons = dict(reasons)
    note = render(reasons)
    shown = [rid for rid in not_available if reasons.get(rid) == "no_own_content"]
    while len(shown) > at_least and not fits(note):
        reasons[shown.pop()] = "fields_did_not_fit"
        note = render(reasons)
    return note


def _index_not_ready(
    not_available: list[str],
    reasons: dict[str, str],
    not_indexed: dict[str, dict[str, Any]],
    record_id_shortener: Any = None,  # noqa: ANN401
) -> dict[str, Any] | None:
    """The typed ``index_not_ready`` answer when every id of a fetch that read nothing is a record the caller may
    read that is still being indexed (KN-09), or whose content this read asked indexing to prepare and that was not
    ready in time (with ``waitedSeconds``, how long ago its parse was asked for); ``None`` otherwise. Only ids past
    the access check are described, so a record the caller may not read never lands here (ADR-OWD-02). Neither is
    a failure: a preparation can outlast many reads, and three failures in a row block the tool for the turn."""
    from app.utils.fetch_full_record import NOT_INDEXED_YET, PREPARING
    from app.utils.not_indexed import INDEX_NOT_READY, is_index_pending

    if not not_available:
        return None
    records: list[dict[str, Any]] = []
    for record_id in not_available:
        entry = not_indexed.get(record_id) or {}
        reason = reasons.get(record_id)
        if reason != PREPARING and (reason != NOT_INDEXED_YET or not is_index_pending(entry.get("status"))):
            return None
        shown = (
            record_id_shortener.shorten_if_known(record_id) if record_id_shortener is not None else record_id
        )
        records.append({
            "recordId": shown, "name": entry.get("name") or "", "indexingStatus": entry.get("status") or "unknown",
            **({"waitedSeconds": entry["waited"]} if "waited" in entry else {}),
        })
    return {"status": INDEX_NOT_READY, "records": records}


def _not_read_note(
    record: dict[str, Any], record_id_shortener: "RecordIdShortener | None" = None,
) -> str:
    """What a record left without room in a multi-record call says instead of
    an empty shell the model would read as "not in the document"."""
    record_id = str(record.get("id") or record.get("virtual_record_id") or "")
    label = (
        record_id_shortener.shorten_if_known(record_id)
        if record_id_shortener is not None else record_id
    )
    return (
        f"\n[Record {label} was not read: this call named more records than one "
        f"result can hold. Call knowledgegraph__fetch_record with "
        f"record_ids=[\"{label}\"] to read it.]\n"
    )


async def _ids_outside_scope(context: "AgentContext", record_ids: list[str]) -> list[str]:
    state = context.tool_state or {}
    # The turn's sources, people and dates all hold here (``ids_outside_scope``); a chat attachment is exempt from all.
    outside = await ids_outside_scope(
        state, context.graph_provider, context.user_id, context.org_id, record_ids, with_dates=True,
    )
    if not outside:
        return outside
    # Publications lay over the scope (SYNC4 S11): an id the scope admits by place goes on to the read gate.
    from app.harness.knowledge.scope_overlay import published_within_scope
    from app.utils.fetch_slack_thread import resolve_user_key

    user_key = await resolve_user_key(context.graph_provider, context.user_id, context.org_id)
    if not user_key:
        return outside
    published = await published_within_scope(state, context.graph_provider, user_key, context.org_id, outside)
    if published:
        # A publication lifts the place scope only: the turn's people and dates still hold.
        for gate in (ids_by_turn_people, ids_by_turn_dates):
            kept = await gate(state, context.graph_provider, context.org_id, sorted(published))
            if kept is not None:
                published &= kept
    return [record_id for record_id in outside if record_id not in published]


async def _readable_known_names(context: "AgentContext", requested: list[str]) -> dict[str, str]:
    """The records this conversation returned earlier that can still be read, with their names, in the order shown.
    Empty when that cannot be checked, or not in time: the reply then lists none, never an earlier list."""
    known = (context.tool_state or {}).get("known_record_names")
    if not isinstance(known, dict):
        return {}
    skip = set(requested)
    asked = [rid for rid in known if rid not in skip][-_KNOWN_RECORDS_CHECKED:]
    if not asked:
        return {}
    from app.harness.knowledge.caller import caller_user_id_of
    from app.harness.knowledge.read_gate import RecordReadGate

    gate = RecordReadGate(
        context.graph_provider, context.org_id, context.user_id,
        caller_user_id=caller_user_id_of(getattr(context, "user_info", None)),
    )
    try:
        async with asyncio.timeout(extra_s(_KNOWN_RECORDS_SECONDS)):
            decided = await gate.decide_many(asked)
    except Exception as exc:
        log_failure(logger, "fetch_record.recovery_list_unchecked", exc, include_error_text=False)
        return {}
    return {rid: known[rid] for rid in asked if decided.get(rid, "denied") != "denied"}


async def _ids_outside_filters(context: "AgentContext", outside: list[str]) -> list[str]:
    """Of ``outside`` (``_ids_outside_scope``), those only the people or dates set on the turn leave out, of records
    the reader (and, on a caller's behalf, the caller) can read: these are said to be outside the filters. Any other
    refusal still reads as an id that does not exist."""
    state = context.tool_state or {}
    if not outside or (turn_people_clauses(state) is None and turn_dates_of(state) is None):
        return []
    from app.harness.knowledge.caller import caller_user_id_of
    from app.modules.retrieval.selection_scope import resolve_user_key

    reader = context.user_id
    user_key = await resolve_user_key(context.graph_provider, reader, context.org_id)
    caller = caller_user_id_of(getattr(context, "user_info", None))
    caller_key = (
        await resolve_user_key(context.graph_provider, caller, context.org_id) if caller and caller != reader else None
    )
    if not user_key or (caller and caller != reader and not caller_key):
        return []
    refused = await ids_refused_by_turn_filters(
        state, context.graph_provider, user_key, context.org_id, outside, caller_key=caller_key,
    )
    return [record_id for record_id in outside if record_id in refused]


# The longest query a focused-read note repeats back; a model's query is a
# phrase, and the note must not grow with a pasted paragraph.
_FOCUS_ECHO_CHARS = 200


def _focused_read_note(query: str) -> str:
    """What a focused read says after its records: it read a part, not the whole."""
    echo = " ".join(query.split())
    if len(echo) > _FOCUS_ECHO_CHARS:
        echo = echo[: _FOCUS_ECHO_CHARS - 1] + "…"
    return (
        f'\n[Focused read for "{echo}": a record too long to read whole shows its '
        "blocks most relevant to that query, with the gaps marked. For another part, "
        "call again with a different query; for the whole record, call without one.]\n"
    )


# Below this a Private-mode fetch would show too little to help; it says so instead of sending a fragment.
MIN_PRIVATE_FETCH_TOKENS = 120
NO_ROOM_NOTE = (
    "[No room is left in this turn to read more of this record. Answer from the passages you have, "
    "and say what they do not cover.]"
)
# Fixed text, so the line costs the same every time and a record's bytes do not depend on the call.
_SHOWING_FORMAT = "\n[showing {shown} of {total} sections]"
# A whole-record read that stopped before the end: the model is told the rest exists, so it does not answer as if
# the list it read were complete.
_CONTINUES_FORMAT = "\n[record continues; {shown} of {total} sections shown]"
SHOWING_NOTE_CHARS = max(len(f.format(shown=99_999, total=99_999)) for f in (_SHOWING_FORMAT, _CONTINUES_FORMAT))
REF_NOT_SHOWN_NOTE = "is not a document shown in this turn"
# Records this turn has read whole (Private mode), so a repeat whole read is answered with a fixed line.
WHOLE_READ_RECORDS_KEY = "private_whole_read_records"
# The earlier read may have stopped before the end (its "record continues" line says so): never claim it was whole.
REPEAT_WHOLE_READ_NOTE = (
    "[This record was already read for this request, as far as this turn had room; reading it again shows nothing "
    "new. Answer from what was read, and say what it does not cover.]"
)
# A whole-record read in a Private mode is in reading order up to this many times the mode's whole-read size, and ranked by
# the request beyond it: on long records whose items are spread out, in-order reads showed 0-2 items where ranked
# reads showed 4-10 (3,000-token fetch, long-set full-record questions).
WHOLE_IN_ORDER_FACTOR = 2


def _private_selection(context: "AgentContext", record: dict[str, Any]) -> dict[str, Any]:
    """How a Private-mode fetch picks a record's parts: the blocks of it this turn already showed, then the query's
    hits, then their neighbours, then headings; no opening slice."""
    from app.agents.agent_loop.private_turn import SHOWN_STATE_KEY
    from app.agents.chat_modes.evidence import block_index_of_url

    record_id = str(record.get("id") or "")
    state = context.tool_state or {}
    shown = [
        index
        for unit in state.get("final_results") or ()
        if ((unit or {}).get("metadata") or {}).get("recordId") == record_id
        and (index := block_index_of_url(unit.get("block_web_url") or "", record_id)) is not None
    ]
    # A passage of several blocks was stored under its first block only; the others were shown too.
    shown += [
        index
        for passage in state.get(SHOWN_STATE_KEY) or ()
        for url, _ in getattr(passage, "blocks", ())
        if (index := block_index_of_url(url, record_id)) is not None
    ]
    return {"first": list(dict.fromkeys(shown)), "opening_share": 0.0, "headings_after_hits": True}


def _section_counts(record: dict[str, Any], outcome: Any) -> tuple[int, int]:  # noqa: ANN401 - RecordRenderOutcome
    """How many of a record's sections (its top-level blocks) a render showed, and how many it has. ``outcome`` is
    the render's outcome, or the set of blocks shown."""
    containers = record.get("block_containers") or {}
    sections = {
        b.get("index", 0)
        for b in (containers.get("blocks") or [])
        if isinstance(b, dict) and b.get("parent_block_index") is None
    }
    shown = outcome if isinstance(outcome, set) else set(outcome.shown_blocks)
    return len(sections & shown), len(sections)


# Many records not available in one fetch: one counted line, so the notes never take the room of what was read.
_UNAVAILABLE_COUNT_NOTE = "\n[{count} of the records asked for are not available to you; answer from the rest.]\n"
# How much of a block's text identifies it in a render.
_BLOCK_HEAD_CHARS = 40


def _kept_part(rendered: str, kept: str) -> str:
    """The start of a record's ``rendered`` text that the cut ``kept`` still holds (the cut keeps a prefix)."""
    start = kept.find(rendered[:200]) if rendered else -1
    if start < 0:
        return ""
    tail = kept[start:]
    length = 0
    while length < min(len(tail), len(rendered)) and tail[length] == rendered[length]:
        length += 1
    return rendered[:length]


def records_shown(
    records: list[dict[str, Any]], unread: set[str], kept_text: dict[str, str],
    imaged: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """The records of a read that reached the model: not one named as unread for room, nor one the final cut took
    whole (``kept_text`` holds what the cut left of each record it shortened) unless an image of it was returned
    (``imaged``), since the images go back after the text cut."""
    shown = []
    for record in records:
        key = str(record.get("id") or record.get("virtual_record_id") or "")
        if key not in unread and (kept_text.get(key) != "" or key in imaged):
            shown.append(record)
    return shown


def _blocks_in(record: dict[str, Any], shown: set[int], kept: str) -> set[int]:
    """The blocks of ``shown`` whose text the kept render still holds (a block with no text of its own stays)."""
    by_index = {
        b.get("index"): b for b in ((record.get("block_containers") or {}).get("blocks") or []) if isinstance(b, dict)
    }
    kept_blocks: set[int] = set()
    for index in shown:
        data = (by_index.get(index) or {}).get("data")
        head = data.strip()[:_BLOCK_HEAD_CHARS] if isinstance(data, str) else ""
        if not head or head in kept:
            kept_blocks.add(index)
    return kept_blocks


def _showing_note(record: dict[str, Any], outcome: Any, *, whole: bool = False) -> str:  # noqa: ANN401 - RecordRenderOutcome
    """The one line a Private-mode fetch adds when it showed part of a record: how many of its sections, and for a
    read of the whole record in order, that the record continues."""
    shown, total = _section_counts(record, outcome)
    if shown >= total:
        return ""
    return (_CONTINUES_FORMAT if whole else _SHOWING_FORMAT).format(shown=shown, total=total)


# One Private-mode turn's fetches, one at a time: the agent runs a response's tool calls together, and each fetch reads
# the turn's fetch reserve, awaits its records, then charges what it rendered.
_PRIVATE_FETCH_LOCK_KEY = "private_fetch_lock"


@gate_once_per_call
async def execute_fetch_record(*, context: "AgentContext", **kwargs: Any) -> tuple["ToolOutput", Any]:  # noqa: ANN401
    """Fetch one or more records end-to-end (``_execute_fetch_record``). In a Private mode the turn's fetches run one
    at a time, so two in one response never both size their render from the same reserve."""
    from app.agents.agent_loop.private_turn import fetch_tokens_left

    if fetch_tokens_left(context) is None:
        return await _fetch_with_refs(context=context, **kwargs)
    lock = context.tool_state.setdefault(_PRIVATE_FETCH_LOCK_KEY, asyncio.Lock())
    async with lock:
        return await _fetch_with_refs(context=context, **kwargs)


async def _fetch_with_refs(
    *,
    context: "AgentContext",
    record_ids: list[str] | str,
    **kwargs: Any,  # noqa: ANN401 - `_execute_fetch_record`'s keywords
) -> tuple["ToolOutput", Any]:
    """`_execute_fetch_record`, and on a fixed-tool Private turn the result names
    each record this turn's evidence showed by its citation id, not its record id: the evidence carries refs only,
    and a continuation hint must name a call the turn accepts."""
    from app.agents.agent_loop.private_turn import (
        evidence_ref_of_records,
        fixed_tool_turn,
    )

    output, mapper = await _execute_fetch_record(context=context, record_ids=record_ids, **kwargs)
    if not fixed_tool_turn(context):
        return output, mapper
    refs = evidence_ref_of_records(context)
    if not refs:
        return output, mapper

    def as_refs(text: str) -> str:
        return _ids_as_refs(text, refs)

    data = output.data
    if isinstance(data, str):
        data = as_refs(data)
    elif isinstance(data, list):
        data = [p.model_copy(update={"text": as_refs(p.text)}) if isinstance(getattr(p, "text", None), str) else p
                for p in data]
    error = as_refs(output.error) if isinstance(output.error, str) else output.error
    return dataclasses.replace(output, data=data, error=error), mapper


# Spans a record id is left alone in: a link (renaming the id there would break it) and code, inline or fenced.
_KEEP_AS_IS_RE = re.compile(r"```.*?```|`[^`\n]*`|\b[a-z][a-z0-9+.\-]*://[^\s<>\"'`)\]]+", re.IGNORECASE | re.DOTALL)


def _ids_as_refs(text: str, refs: dict[str, str]) -> str:
    """``text`` with each whole record id of ``refs`` (not one inside a longer id: "rec-1" in "rec-12") replaced by
    its ref, outside links and code."""
    if not refs:
        return text
    ids = re.compile(
        r"(?<![\w-])(" + "|".join(re.escape(i) for i in sorted(refs, key=len, reverse=True)) + r")(?![\w-])"
    )
    out: list[str] = []
    last = 0
    for keep in _KEEP_AS_IS_RE.finditer(text):
        out.append(ids.sub(lambda m: refs[m.group(1)], text[last:keep.start()]))
        out.append(keep.group(0))
        last = keep.end()
    out.append(ids.sub(lambda m: refs[m.group(1)], text[last:]))
    return "".join(out)


async def _execute_fetch_record(
    *,
    context: "AgentContext",
    virtual_records: dict[str, Any],
    citation_ref_mapper: Any,  # noqa: ANN401
    record_ids: list[str] | str,
    reason: str = DEFAULT_FETCH_REASON,
    start_block: int = 0,
    max_blocks: int | None = None,
    start_block_sent: bool = False,
    query: str | None = None,
    whole_record: bool = False,
) -> tuple["ToolOutput", Any]:
    """Fetch one or more records end-to-end.

    Returns ``(output, ref_mapper)``. The mapper comes back rather than being
    stashed here, and is the SAME object passed in unless a record was actually
    rendered -- that identity is how the caller tells an update from a no-op.

    ``start_block_sent`` says the model named ``start_block`` itself, which is
    how an explicit 0 after a relevance selection is told from the default.

    ``query`` (``TARGETED_RETRIEVAL`` only) asks for part of each record: its
    blocks most relevant to the query, within ``FOCUSED_READ_MAX_CHARS`` per
    record, rather than the whole record. A record that fits that size is read
    whole; a continuation (``start_block`` > 0) reads in order from there,
    within the same size. Ignored under THOROUGH_RETRIEVAL's full-read policy.

    ``whole_record`` (the model's ``mode="full"``) reads each record from its start in reading order, as a request
    the router judged to need the whole document does. In a Private mode the ids may also be citation ids of this
    turn's evidence (``record_ids_for_refs``); one that names nothing this turn showed is answered as not available.
    """
    from app.agent_loop_lib.tools.base import ToolOutput
    from app.agents.actions.knowledge_graph.ops.id_recovery import unresolved_id_hint
    from app.agents.actions.knowledge_graph.ops.results import (
        dedupe_append_tool_records,
    )
    from app.agents.agent_loop.answer_rules import READ_RECORDS_IN_FULL_STATE_KEY
    from app.agents.agent_loop.private_turn import (
        PARTIAL_READ_STATE_KEY,
        WHOLE_RECORD_READS_STATE_KEY,
        fetch_chars_within,
        fetch_text_within,
        fetch_tokens_left,
        note_fetch_spent,
        note_partial_coverage,
        record_ids_for_refs,
        turn_profile,
        whole_fetch_tokens,
    )
    from app.agents.agent_loop.tool_adapter import _to_tool_output
    from app.harness.knowledge.caller import caller_user_id_of
    from app.modules.agents.chat_extension import get_chat_extension
    from app.modules.agents.qna.chat_state import remember_record_ids
    from app.modules.pipeline.parse_now import ParseNow, optional_redis
    from app.modules.retrieval.context.hit_choice import (
        keep_shown_locations,
        within_choice,
    )
    from app.modules.retrieval.context.targeted import (
        focused_read_chars,
        targeted_retrieval_enabled,
    )
    from app.utils.chat_helpers import (
        CITE_BLOCK_REFS_HINT,
        ImageBudget,
        _renderable_block_indices,
        image_dict_to_part,
        note_read_neighbours,
        record_image_uris,
        record_to_message_content,
    )
    from app.utils.fetch_full_record import (
        NO_OWN_CONTENT,
        STORAGE_ERROR,
        UNAVAILABLE,
        create_fetch_full_record_tool,
    )
    from app.utils.image_admission import ImageOrigin, admission_from_state
    from app.utils.record_block_selection import (
        build_selection_query,
        estimate_frame_chars,
        estimate_render_chars,
        select_relevant_blocks,
    )
    from app.utils.render_budget import (
        FETCH_SAFETY_MAX_BLOCKS,
        RecordRenderOutcome,
        fair_shares,
        fetch_size_by_chars_enabled,
        resolve_render_budget,
    )

    if isinstance(record_ids, str):
        record_ids = [record_ids]

    # TEMPORARY token-savings experiment (opt-in, disabled by default — see
    # `ChatQuery.enableRecordIdShortening`): resolve any short "R<n>" labels
    # (assigned by whichever knowledge tool ran first — see
    # `RecordIdShortener` in `utils/chat_helpers.py`) back to full Record
    # IDs before matching against `virtual_records`. IDs the model got
    # elsewhere are never shortened and pass through unchanged. Created
    # here (not just read) so a fetch that happens to be the first
    # knowledge call this request still shortens the ids it prints below.
    # `None` when the flag is off — record_ids pass through untouched.
    from app.utils.chat_helpers import get_record_id_shortener_if_enabled
    record_id_shortener = get_record_id_shortener_if_enabled(context.tool_state)
    if record_id_shortener is not None:
        record_ids = [record_id_shortener.resolve(rid) for rid in record_ids]

    # Intra-call only. Do NOT extend this to skip records fetched by an earlier
    # call: `shape_tool_result_clearing` drops stale fetch results and tells the
    # model to re-call with the same arguments, which such a guard would refuse.
    # After resolve so a short label and its full id collapse to one entry.
    record_ids, refused_refs = record_ids_for_refs(context, record_ids)
    if refused_refs and not record_ids:
        return ToolOutput(
            success=False, error_code="not_found",
            error=f"{', '.join(refused_refs)} {REF_NOT_SHOWN_NOTE}. Use the id of a <doc> or a search result shown "
            "in this turn.",
        ), citation_ref_mapper
    record_ids = list(dict.fromkeys(record_ids))
    requested_max = _requested_max_blocks(max_blocks)
    by_chars = fetch_size_by_chars_enabled()
    if by_chars:
        # Characters decide how much is read. Some models send `max_blocks`
        # on every call by habit, so it is honoured only where it is a real
        # request: continuing a record from the offset it was handed.
        honoured = requested_max if start_block > 0 else None
        block_cap = min(FETCH_SAFETY_MAX_BLOCKS, honoured or FETCH_SAFETY_MAX_BLOCKS)
    else:
        block_cap = resolve_block_cap(requested_max)
    # One allowance for the whole call, split fairly between its records: N
    # records must not each get a full window's worth. Sized from the model
    # actually answering.
    budget = resolve_render_budget(context.context_length, max_blocks=block_cap)
    # Under THOROUGH_RETRIEVAL's full-read policy the records are read whole.
    focus = (
        (query or "").strip()
        if targeted_retrieval_enabled()
        and not context.tool_state.get(READ_RECORDS_IN_FULL_STATE_KEY)
        else ""
    )
    focused_limit = focused_read_chars() if focus else None
    if focused_limit is not None:
        # A focused read asks for a part: each record gets the focused size,
        # never more than the read it replaces.
        budget.max_chars = min(budget.max_chars, focused_limit * max(len(record_ids), 1))

    # A summary, an overview, "list every ..." -- the answer is a property of the whole document, and the parts
    # relevance would drop are exactly the ones whose absence changes the answer. Read it whole (in order, or ranked
    # when far too long) and let the model continue; the router already classified the request
    # (`needs_whole_document`, set in `router.py`), or the model asked for the whole record. A focused read is the
    # model asking for one part, whatever the question.
    wants_everything = not focus and (whole_record or bool(
        getattr(context, "needs_whole_document", False)
        or context.tool_state.get("needs_whole_document")
    ))
    # A Private mode reads within what the turn has left, a whole read with more room (None: today's sizing).
    private_tokens = fetch_tokens_left(context, whole=wants_everything)
    read_whole: set[str] = context.tool_state.setdefault(WHOLE_READ_RECORDS_KEY, set()) if private_tokens is not None else set()
    if wants_everything and read_whole and start_block == 0 and not start_block_sent:
        # A second whole read of a record shows what the first one did (same order or ranking, less room): a small
        # model repeats the call instead of answering. Records not read whole yet are still read, and a read the
        # model aims (a start block, even 0: in order after a ranked read) is not a repeat.
        record_ids = [record_id for record_id in record_ids if record_id not in read_whole]
        if not record_ids:
            return ToolOutput(success=True, data=REPEAT_WHOLE_READ_NOTE), citation_ref_mapper
    if private_tokens is not None and private_tokens < MIN_PRIVATE_FETCH_TOKENS:
        if wants_everything:
            context.tool_state[PARTIAL_READ_STATE_KEY] = True
        return ToolOutput(success=True, data=NO_ROOM_NOTE), citation_ref_mapper

    config_service = getattr(context, "config_service", None) or getattr(context.graph_provider, "config_service", None)

    async def by_turn(ids: set[str]) -> set[str] | None:
        return await ids_by_turn_filters(context.tool_state, context.graph_provider, context.org_id, ids)

    choice = get_chat_extension().hit_choice(context.tool_state)
    if choice is not None:
        # The records asked for are read whatever it says; what their headers name beside them follows it.
        await choice.matches(record_ids, lambda record_id: [record_id], best=len(record_ids))
    structured_tool = create_fetch_full_record_tool(
        virtual_records,
        org_id=context.org_id,
        graph_provider=context.graph_provider,
        user_id=context.user_id,
        caller_user_id=caller_user_id_of(getattr(context, "user_info", None)),
        connection_sources=connection_sources_of((context.tool_state or {}).get("filters")),
        # The turn's people and dates: the links named beside a record keep to them.
        admit_ids=within_choice(choice, by_turn),
        admit_links=within_choice(choice, by_turn, around=True),
        # Read as a service agent, a run still opens the files its asker uploaded to this chat.
        asker_uploads=lambda ids: askers_own_uploads(
            context.tool_state, context.graph_provider, context.org_id, ids,
        ),
        # A continuation reads what the first page left stored; it never starts a parse.
        parse_now=(
            ParseNow(config_service, logger, redis_provider=await optional_redis(config_service, logger))
            if config_service is not None and start_block == 0 else None
        ),
    )
    try:
        # A record outside what the turn is limited to (its sources or its
        # people) is answered like one that does not exist.
        outside = await _ids_outside_scope(context, record_ids)
        unexplained: list[str] = []
        try:
            filtered = await _ids_outside_filters(context, outside)
        except Exception as exc:
            # Only the explanation needs this check, so the rest are still read. The refused ids stay unread and are
            # said to be unreadable right now, never "not available": a failed read is not an absence. The same words
            # for every refused id, so they say nothing of which exist.
            log_failure(logger, "fetch_record.filter_explanation_failed", exc, include_error_text=False)
            filtered, unexplained = [], list(outside)
        readable = [record_id for record_id in record_ids if record_id not in outside]
        result = (
            await structured_tool.coroutine(record_ids=readable, reason=reason)
            if readable else {"ok": False, "not_available_ids": []}
        )
        if isinstance(result, dict):
            await keep_shown_locations(choice, result.get("records") or [])
            await keep_shown_locations(choice, (result.get("not_indexed_records") or {}).values(), text="context")
        # A ref this turn did not show reads like an id that does not exist.
        outside = [*outside, *refused_refs]
        if outside and isinstance(result, dict):
            result["not_available_ids"] = [*(result.get("not_available_ids") or []), *outside]
            if filtered or unexplained:
                result["unavailable_reasons"] = {
                    **(result.get("unavailable_reasons") or {}), **dict.fromkeys(filtered, OUTSIDE_FILTERS),
                    **dict.fromkeys(unexplained, STORAGE_ERROR),
                }
    except Exception as exc:
        # The graph's own error text is never shown: a store failure says only "try again".
        error = unavailable_message() if isinstance(exc, PermissionVerificationUnavailableError) else str(exc)
        return ToolOutput(success=False, error=error), citation_ref_mapper

    reasons_now = (result.get("unavailable_reasons") or {}) if isinstance(result, dict) else {}
    unresolved_now = [
        rid for rid in (result.get("not_available_ids") or [])
        if reasons_now.get(rid, UNAVAILABLE) == UNAVAILABLE
    ] if isinstance(result, dict) else []
    recovery_hint = unresolved_id_hint(
        unresolved_now,
        requested=record_ids,
        known_record_names=await _readable_known_names(context, record_ids),
        shortener=record_id_shortener,
    ) if unresolved_now else ""

    def name_pending() -> None:
        """A record still being indexed is described by name and status (KN-09): it is named among the call's records
        as a read one is, so the answer's label lists it and only its readers see the answer."""
        pending = result.get("not_indexed_records") if isinstance(result, dict) else None
        if not isinstance(pending, dict) or not pending:
            return
        remember_record_ids(
            context.tool_state, pending,
            names={str(rid): str(entry.get("name") or "") for rid, entry in pending.items() if isinstance(entry, dict)},
        )
        for entry in pending.values():
            if isinstance(entry, dict):
                note_read_neighbours(context.tool_state, {"context_metadata": entry.get("context")})

    if isinstance(result, dict) and result.get("ok") and result.get("records"):
        parts: list[str] = []
        rendered_of: dict[str, str] = {}
        ref_mapper = citation_ref_mapper
        records = result["records"]
        # Without `is_multimodal_llm` a record that IS an image (an uploaded
        # PNG whose only block is an IMAGE) renders to an empty string.
        # `collected_images` keeps the images out of the text join so they
        # can ride the multipart return below instead of being dropped.
        # A Private-mode whole read of a record more than this many characters is ranked, not read from the start.
        whole_in_order_chars: int | None = None
        if private_tokens is not None:
            budget.max_chars = min(budget.max_chars, fetch_chars_within(private_tokens, records))
            mode_fetch_tokens = whole_fetch_tokens(turn_profile(context).budget) or private_tokens
            whole_in_order_chars = WHOLE_IN_ORDER_FACTOR * fetch_chars_within(mode_fetch_tokens, records)
            budget.charge_framing_chars(len(records) * SHOWING_NOTE_CHARS)
        image_budget: ImageBudget = context.tool_state.setdefault("image_budget", ImageBudget())
        admission = admission_from_state(context.tool_state)
        collected_images: list[dict[str, Any]] = []
        images_of: dict[str, list[dict[str, Any]]] = {}
        # The model's query names the part it needs; the question would pull
        # the ranking back toward the passages search already showed.
        selection_query = focus or build_selection_query(context.query, reason)
        selected_before: set[str] = context.tool_state.setdefault(FETCH_SELECTED_RECORDS_KEY, set())

        # Everything the result carries besides the records is held back
        # first, so the records cannot push it past the tool-result cap. The
        # notes are measured with full ids, which shortening only shrinks.
        entity_note = await _named_entity_note(context, records)
        budget.charge_framing(entity_note)
        focus_note = _focused_read_note(focus) if focus else ""
        budget.charge_framing(focus_note)
        not_available = result.get("not_available_ids", [])
        unavailable_reasons = result.get("unavailable_reasons") or {}

        def describe_unavailable(why: dict[str, str]) -> str:
            return _unavailable_note(
                not_available, why, record_id_shortener, result.get("not_indexed_records"), turn_filter_name(context.tool_state),
            )

        unavailable_note = describe_unavailable(unavailable_reasons)
        if private_tokens is not None:
            unavailable_note = _fields_within(
                describe_unavailable, not_available, unavailable_reasons,
                lambda note: fetch_text_within(note, private_tokens // 4) == note, at_least=0,
            )
        if (
            private_tokens is not None and unavailable_note
            and fetch_text_within(unavailable_note, private_tokens // 4) != unavailable_note
        ):
            # Many records not available: one counted line keeps the room for what was read.
            unavailable_note = _UNAVAILABLE_COUNT_NOTE.format(count=len(not_available))
        else:
            name_pending()
        budget.charge_framing_chars(
            len(CITE_BLOCK_REFS_HINT)
            + len(unavailable_note)
            + len(recovery_hint)
        )

        estimates = [estimate_render_chars(record, start_block) for record in records]
        selected_now = False
        unread: set[str] = set()
        for position, record in enumerate(records):
            record_key = str(record.get("id") or record.get("virtual_record_id") or "")
            budget.begin_record(record_key)
            # Fair shares for this record and the ones after it, re-planned
            # after every render so room a record did not use passes on. A
            # record may use everything not reserved for the later ones: the
            # estimate is rough, and a record that fits must not be cut short.
            remaining = budget.call_chars_remaining
            shares = fair_shares(estimates[position:], remaining)
            # The floor makes room for the records after this one; the last
            # record takes the rest of the call, however small, and is read
            # (a clipped prefix if need be) so that a retry advances.
            later = position < len(records) - 1
            if later and shares[0] < min(_MIN_RECORD_SHARE_CHARS, estimates[position]):
                unread.add(record_key)
                note = _not_read_note(record, record_id_shortener)
                budget.charge_framing(note)
                parts.append(note)
                continue
            limit = remaining - sum(shares[1:])
            if focused_limit is not None:
                # Room a smaller record left is not passed on: each record of a
                # focused read keeps to the focused size.
                limit = min(limit, focused_limit)
            budget.allot(record_key, limit)
            fits = estimates[position] <= limit
            # A continuation follows the pointer the model was handed, and an
            # explicit 0 on a record already shown by relevance is the model
            # asking for the in-order read the hint offered. Ranking either
            # again would return the blocks it already has.
            in_order = start_block > 0 or (start_block_sent and record_key in selected_before)
            # A record that does not fit loses something. Losing the tail is
            # the worst choice for the questions this tool answers, so the
            # blocks are ranked against what the model is looking for and the
            # gaps are announced.
            include_blocks = None
            # A whole read in order shows a record's opening; past twice what one fetch holds, the opening is a
            # small share of it, and the blocks that match the request show more of what it asks for.
            ranked_whole = (
                wants_everything and whole_in_order_chars is not None and estimates[position] > whole_in_order_chars
            )
            if not (fits or (wants_everything and not ranked_whole) or in_order):
                include_blocks = await select_relevant_blocks(
                    record=record,
                    virtual_record_id=record.get("virtual_record_id"),
                    query=selection_query,
                    retrieval_service=context.retrieval_service,
                    user_id=context.user_id,
                    org_id=context.org_id,
                    budget=budget,
                    reserve=estimate_frame_chars(record, selection=True),
                    **(_private_selection(context, record) if private_tokens is not None else {}),
                )
            # The character allowance bounds size. A block count only limits
            # an in-order read of a record too large for its share, or what
            # the model asked for; it never cuts a record that fits or a
            # selection, which was sized by characters already.
            if by_chars:
                budget.allot(
                    record_key, limit, max_blocks=block_cap,
                    unbounded_blocks=include_blocks is not None,
                )
            else:
                budget.allot(
                    record_key, limit,
                    max_blocks=requested_max if fits else block_cap,
                    unbounded_blocks=include_blocks is not None or (fits and requested_max is None),
                )
            # The render is synchronous and this path is not: an image that
            # needs downscaling to the model's per-image limits is a Pillow
            # decode/resize/encode (~600 ms for a 4000x3000 page scan), and
            # inline that blocks every other request on the loop. Decide them
            # on a worker thread first so the render only reads the cache.
            if context.is_multimodal_llm:
                await admission.warm(record_image_uris(record))
            images_before = len(collected_images)
            content_list, ref_mapper = record_to_message_content(
                record,
                ref_mapper=ref_mapper,
                start_block=start_block,
                is_multimodal_llm=context.is_multimodal_llm,
                collected_images=collected_images,
                image_budget=image_budget,
                image_admission=admission,
                image_origin=ImageOrigin.FETCHED_RECORD,
                budget=budget,
                include_blocks=include_blocks,
            )
            rendered = "".join(
                item["text"] for item in content_list if item.get("type") == "text"
            )
            images_of[record_key] = collected_images[images_before:]
            outcome = budget.outcome(record_key)
            if include_blocks is not None and outcome.stop_reason == "selection":
                selected_before.add(record_key)
            if include_blocks is not None:
                selected_now = True
            if start_block > 0 and outcome.blocks_rendered == 0:
                indices = _renderable_block_indices(record)
                if not any(index >= start_block for index in indices):
                    last = max(indices) if indices else -1
                    note = (
                        f"\n[No blocks at offset {start_block}: this record's last "
                        f"renderable block is {last}.]\n"
                    )
                    budget.charge_framing(note)
                    rendered += note
            if private_tokens is not None:
                if wants_everything and start_block == 0 and outcome.blocks_rendered > 0:
                    # Only a read from the start that showed the record counts as its whole read: a continuation
                    # (or an offset past the end) must not turn away a later read from the start.
                    read_whole.add(record_key)
                note = _showing_note(record, outcome, whole=wants_everything)
                if note and wants_everything:
                    context.tool_state[PARTIAL_READ_STATE_KEY] = True
                    note_partial_coverage(
                        context, *_section_counts(record, outcome), record.get("record_name"), record.get("id"),
                    )
                rendered += note
            parts.append(rendered)
            rendered_of[record_key] = rendered

        text = "\n".join(parts)
        cut_short: set[str] = set()
        kept_text: dict[str, str] = {}
        if private_tokens is not None:
            # The render is sized in characters from a sample of the records; the reserve is in tokens, so a read of
            # denser text (CJK after ASCII) is cut here to what is left once every note after it is counted.
            within = fetch_text_within(text, private_tokens, (
                (focus_note if focus and selected_now else "") + entity_note + CITE_BLOCK_REFS_HINT
                + unavailable_note + recovery_hint
            ))
            if within != text:
                # The cut keeps a prefix: a record whose render it does not hold whole was not read to its end, and
                # its coverage is what the kept text shows.
                cut_short = {key for key, rendered in rendered_of.items() if rendered not in within}
                kept_text = {key: _kept_part(rendered_of[key], within) for key in cut_short}
            text = within
        if focus and selected_now:
            text += focus_note
        text += entity_note
        # TEMPORARY token-savings experiment: shorten every "Record ID:"
        # this fetch prints back down to the same "R<n>" label the model
        # already saw — see `RecordIdShortener`. No-op (full ids as-is)
        # when the flag is off.
        if record_id_shortener is not None:
            text = record_id_shortener.shorten_record_ids_in_text(text)
        text += CITE_BLOCK_REFS_HINT
        text += unavailable_note
        text += recovery_hint
        if private_tokens is not None:
            note_fetch_spent(context, text)

        read_now = {
            str(record["id"]): record.get("record_name") or ""
            for record in result["records"] if record.get("id")
        }
        remember_record_ids(context.tool_state, read_now, names=read_now)
        # A read shows the record's own text, so it joins the run's shown records as a search's records do. A record
        # reached by id (from a listing, a lookup or a navigation) was otherwise held there only as a listing's row.
        imaged = {
            key for key, images in images_of.items()
            if context.is_multimodal_llm and any(image_dict_to_part(image) is not None for image in images)
        }
        context.tool_state["tool_records"] = dedupe_append_tool_records(
            context.tool_state.get("tool_records"), records_shown(result["records"], unread, kept_text, imaged),
        )
        for record in result["records"]:
            rid = record.get("id")
            if not rid:
                continue
            # Only a record read end to end counts as fetched: this set is what
            # hides records from candidate lists, and hiding one the model has
            # only partly seen is how a follow-up question loses its source.
            record_key = str(record.get("id") or record.get("virtual_record_id") or "")
            outcome = (
                RecordRenderOutcome(
                    record_id=record_key, stopped_at_block=start_block, stop_reason="not_read",
                )
                if record_key in unread else budget.outcome(record_key)
            )
            if record_key not in unread:
                note_read_neighbours(context.tool_state, record)
            # A continuation that rendered nothing (an offset past the end)
            # read nothing, so it cannot finish a record.
            complete = (
                outcome.complete and (outcome.blocks_rendered > 0 or start_block == 0) and record_key not in cut_short
            )
            shown_blocks = set(outcome.shown_blocks)
            if record_key in kept_text:
                # The final cut took the tail: what the model got is the blocks the kept text still holds.
                shown_blocks = _blocks_in(record, shown_blocks, kept_text[record_key])
                if wants_everything:
                    context.tool_state[PARTIAL_READ_STATE_KEY] = True
                    note_partial_coverage(
                        context, *_section_counts(record, shown_blocks), record.get("record_name"), record.get("id"),
                    )
            if complete:
                context.full_records_fetched.add(rid)
                context.tool_state.setdefault("full_records_fetched", set()).add(rid)
                if start_block == 0:
                    # Read from its first section to its last: a continuation that reaches the end does not count.
                    context.tool_state.setdefault(WHOLE_RECORD_READS_STATE_KEY, set()).add(rid)
            if getattr(context, "include_retrieval_context", False):
                # The record lands in `virtual_record_id_to_result` whole, but
                # only the budgeted blocks reach the model; the ledger reports
                # that difference, which nothing else records.
                context.tool_state.setdefault("fetch_render_outcomes", {}).setdefault(
                    str(rid), [],
                ).append({
                    "virtualRecordId": record.get("virtual_record_id"),
                    "startBlock": start_block,
                    "blocksRendered": outcome.blocks_rendered,
                    "complete": complete,
                    "truncatedBy": (
                        None if complete
                        else "reserve" if record_key in cut_short
                        else outcome.stop_reason or ("past_end" if outcome.complete else "chars")
                    ),
                    "requestedMaxBlocks": requested_max,
                    "startBlockSent": start_block_sent,
                    "shownBlocks": sorted(shown_blocks),
                    "tableTruncation": (
                        {
                            "blockGroupIndex": outcome.table_truncation.group_index,
                            "rowsShown": outcome.table_truncation.rows_shown,
                            "rowsTotal": outcome.table_truncation.rows_total,
                        }
                        if outcome.table_truncation is not None else None
                    ),
                })

        if collected_images and context.is_multimodal_llm:
            # Mirrors `retrieval.py`'s matching branch: multipart `data`
            # flows through `ToolOutput` -> `ToolResult.content` ->
            # `ToolMessage.content` unchanged; a transport that cannot carry
            # images in a tool result relocates them itself.
            from app.agent_loop_lib.core.messages import TextPart

            image_parts = [
                part for img in collected_images
                if (part := image_dict_to_part(img)) is not None
            ]
            if image_parts:
                return ToolOutput(success=True, data=[TextPart(text=text), *image_parts]), ref_mapper

        return ToolOutput(success=True, data=text), ref_mapper

    if isinstance(result, dict) and not result.get("ok") and result.get("not_available_ids"):
        name_pending()
        message = str(result.get("error") or "None of the requested records were available.")
        note = _unavailable_note(
            result["not_available_ids"], result.get("unavailable_reasons", {}), record_id_shortener,
            result.get("not_indexed_records"), turn_filter_name(context.tool_state),
        )
        message += note + recovery_hint
        reasons = result.get("unavailable_reasons") or {}
        if any(reasons.get(rid) == NO_OWN_CONTENT for rid in result["not_available_ids"]):
            # A folder, release or iteration was read: its fields are all of it. Any other id says its own reason
            # beside it, as next to a record with text.
            if private_tokens is not None:
                note = _fields_within(
                    lambda why: _unavailable_note(
                        result["not_available_ids"], why, record_id_shortener, result.get("not_indexed_records"),
                        turn_filter_name(context.tool_state),
                    ),
                    result["not_available_ids"], reasons,
                    lambda text: fetch_text_within(text, private_tokens, recovery_hint) == text, at_least=1,
                )
                note = fetch_text_within(note, private_tokens, recovery_hint)
                note_fetch_spent(context, note + recovery_hint)
            return ToolOutput(success=True, data=(note + recovery_hint).strip()), citation_ref_mapper
        if all(reasons.get(rid) == OUTSIDE_FILTERS for rid in result["not_available_ids"]):
            # The tool worked: the user's own filters leave these out. Not a failure, and not a missing record.
            shown = [
                record_id_shortener.shorten_if_known(rid) if record_id_shortener is not None else rid
                for rid in result["not_available_ids"]
            ]
            return ToolOutput(success=True, data=json.dumps({
                "status": OUTSIDE_FILTERS, "recordIds": shown,
                "message": outside_filters_note(turn_filter_name(context.tool_state)),
            })), citation_ref_mapper
        pending = _index_not_ready(
            result["not_available_ids"], reasons, result.get("not_indexed_records") or {}, record_id_shortener,
        )
        if pending is not None:
            # KN-09: the records exist and may be read; they are not indexed yet, or are being prepared. Not a failure.
            return ToolOutput(success=True, data=json.dumps({**pending, "message": message})), citation_ref_mapper
        # Missing, unreadable and outside the turn's scope read alike (QA27); the person sees the code's words.
        hidden = all(reasons.get(rid, UNAVAILABLE) == UNAVAILABLE for rid in result["not_available_ids"])
        return ToolOutput(
            success=False, error=message, error_code="not_found" if hidden else None,
        ), citation_ref_mapper

    return _to_tool_output(result), citation_ref_mapper
