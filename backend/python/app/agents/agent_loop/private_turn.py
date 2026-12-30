"""The agent loop's side of a Private-mode chat turn: the profile the turn was built with, the earlier turns it
replays, and the records it showed this asker.

The route puts the turn's `ChatProfile` in the tool state (`PROFILE_STATE_KEY`); with none there the turn is a
cloud turn and nothing here changes it.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re
from typing import TYPE_CHECKING, Any, Final

from app.agents.chat_modes.private_mode import CLOUD_PROFILE, ChatProfile

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.agent_loop_lib.agent import Agent
    from app.agents.agent_loop.context import AgentContext
    from app.ai_mode.budget import EndpointBudget

logger = logging.getLogger(__name__)
# Set while the extent seam measures a turn it has not placed yet: the shares are reported only when evidence is placed.
_measuring: contextvars.ContextVar[bool] = contextvars.ContextVar("private_turn_measuring", default=False)


@contextlib.contextmanager
def measuring_only() -> Iterator[None]:
    """`evidence_share` within the block computes without logging the share it gives."""
    token = _measuring.set(True)
    try:
        yield
    finally:
        _measuring.reset(token)

PROFILE_STATE_KEY: Final = "chat_profile"
# This turn's passages (`evidence.ShownPassage`).
SHOWN_STATE_KEY: Final = "private_evidence"
# Tokens this turn's fetch_record results have used.
FETCH_SPENT_STATE_KEY: Final = "private_fetch_spent"
# The messages' budget of this turn's model calls (the prompt cap less the system prompt and tools), and the tokens
# of the earlier turns replayed into it.
MESSAGE_BUDGET_STATE_KEY: Final = "private_message_budget"
HISTORY_TOKENS_STATE_KEY: Final = "private_history_tokens"
# Tokens of this turn's user message as placed: the request, the evidence and its notes.
PLACED_TOKENS_STATE_KEY: Final = "private_placed_tokens"
# The record a whole-document request is about, read by the server into the first model call (`setup.py`).
WHOLE_READ_TARGET_STATE_KEY: Final = "private_whole_read_target"
# What a server-read turn restores when the read returns nothing: the ordinary evidence (`setup.py`).
WHOLE_READ_FALLBACK_STATE_KEY: Final = "private_whole_read_fallback"
# The history a server-read turn keeps so the read has room (tokens and turns), set where the read is decided and
# applied by `shrink_history_for_read`.
WHOLE_READ_HISTORY_STATE_KEY: Final = "private_whole_read_history"
# Of `whole_fetch_tokens`, the share a server read must get; the history gives way for it, never the evidence.
WHOLE_READ_SHARE: Final = 0.75
# A request that leans on the conversation ("that document", "and what about section 3?"): it keeps the last two
# exchanges, not one, when the history gives way for a read.
_REFERS_BACK_RE: Final = re.compile(
    r"^\s*(?:and|also|but|so|then|what about|how about)\b|\b(?:that|those|it|its|them|they|their|the same|"
    r"the (?:other|former|latter|previous|second|first|third|last|above)|above|earlier|previous(?:ly)?|again|"
    r"this one|that one|same (?:for|as|with)|expand on|more (?:on|about)|point \d+)\b",
    re.IGNORECASE,
)
# Set when a fetch meant to read a whole record stopped before its end: the answer then covers only part of it.
PARTIAL_READ_STATE_KEY: Final = "private_partial_read"
# The records a request that needs whole documents was shown only parts of: an answer covers only part until each is
# read to its end.
PARTIAL_EVIDENCE_STATE_KEY: Final = "private_partial_evidence"


def turn_profile(context: AgentContext | Any) -> ChatProfile:  # noqa: ANN401 - an AgentContext or a stand-in
    state = getattr(context, "tool_state", None) or {}
    profile = state.get(PROFILE_STATE_KEY) if isinstance(state, dict) else None
    return profile if isinstance(profile, ChatProfile) else CLOUD_PROFILE


def fixed_tool_turn(context: AgentContext | Any) -> bool:  # noqa: ANN401
    """Whether this turn runs a Private profile that fixes its tool set (compact, compact_plus): the only turns that
    take a fetch by citation id, a whole-record mode, the whole-document hint and the partial-answer note. Cloud and
    a Private mode on the standard profile (gpu_large) run exactly as before."""
    profile = turn_profile(context)
    return profile.private and profile.tools is not None


def shown_record_ids(context: AgentContext | Any) -> frozenset[str]:  # noqa: ANN401
    """The records shown to this asker in this turn: what a tool call the model wrote as text may name."""
    state = getattr(context, "tool_state", None) or {}
    ids: set[str] = set()
    for unit in state.get("final_results") or ():
        record_id = ((unit or {}).get("metadata") or {}).get("recordId")
        if record_id:
            ids.add(str(record_id))
    for record in (state.get("virtual_record_id_to_result") or {}).values():
        if isinstance(record, dict) and record.get("id"):
            ids.add(str(record["id"]))
    if fixed_tool_turn(context):
        # The compact prompt has the model fetch a passage by its citation id: the refs this turn's evidence holds,
        # as `record_ids_for_refs` resolves them (never an earlier turn's ref on the mapper).
        mapper = state.get("citation_ref_mapper")
        record_of_url = {
            unit.get("block_web_url"): str(record_id) for unit in state.get("final_results") or ()
            if (record_id := ((unit or {}).get("metadata") or {}).get("recordId"))
        }
        ids.update(
            ref for ref, url in (getattr(mapper, "ref_to_url", None) or {}).items()
            if _shown_record_of(url, record_of_url, state)
        )
    return frozenset(ids)


_REF_RE: Final = re.compile(r"ref\d+")


def record_ids_for_refs(context: AgentContext | Any, ids: list[str]) -> tuple[list[str], list[str]]:  # noqa: ANN401
    """The fetch's ids with each citation id (``refN``) of this turn's evidence turned into its record's id, and the
    citation ids that name nothing this turn showed. A ref resolves only through a passage this turn retrieved for
    this asker (``final_results``), never through the mapper alone, which may hold an earlier turn's ids. Outside a
    fixed-tool Private turn (`fixed_tool_turn`) the ids are returned as they are."""
    if not fixed_tool_turn(context) or not any(_REF_RE.fullmatch(i.strip()) for i in ids):
        return ids, []
    state = getattr(context, "tool_state", None) or {}
    mapper = state.get("citation_ref_mapper")
    ref_to_url = mapper.ref_to_url if mapper is not None else {}
    record_of_url = {
        unit.get("block_web_url"): str(record_id)
        for unit in state.get("final_results") or ()
        if (record_id := ((unit or {}).get("metadata") or {}).get("recordId"))
    }
    resolved: list[str] = []
    refused: list[str] = []
    for value in ids:
        if not _REF_RE.fullmatch(value.strip()):
            resolved.append(value)
        elif record_id := _shown_record_of(ref_to_url.get(value.strip()), record_of_url, state):
            resolved.append(record_id)
        else:
            refused.append(value)
    return resolved, refused


_PREVIEW_RECORD_RE: Final = re.compile(r"/record/([^/?#]+)/preview")


def _shown_record_of(url: str | None, record_of_url: dict[Any, str], state: dict[str, Any]) -> str | None:
    """The record a ref's link names, when this turn showed it: a passage this turn retrieved, or a block of one of
    this turn's own attachments (never an earlier turn's)."""
    if not url:
        return None
    if record_id := record_of_url.get(url):
        return record_id
    from app.agents.agent_loop.hooks.attachment_resolver import (
        CURRENT_ATTACHMENT_RECORDS_KEY,
    )

    match = _PREVIEW_RECORD_RE.search(url)
    attached = state.get(CURRENT_ATTACHMENT_RECORDS_KEY) or ()
    return match.group(1) if match and match.group(1) in attached else None


def whole_fetch_tokens(budget: EndpointBudget) -> int | None:
    """The most one whole-record read may use: ``full_fetch_tokens``, never less than an ordinary fetch."""
    if budget.fetch_tokens is None:
        return None
    return max(budget.full_fetch_tokens or 0, budget.fetch_tokens)


def evidence_ref_of_records(context: AgentContext | Any) -> dict[str, str]:  # noqa: ANN401
    """For each record this turn's evidence showed, the first citation id it was shown under: what a fetch result
    names it by on a fixed-tool turn, so the prompt carries refs, not record ids."""
    state = getattr(context, "tool_state", None) or {}
    mapper = state.get("citation_ref_mapper")
    url_to_ref = mapper.url_to_ref if mapper is not None else {}
    refs: dict[str, str] = {}
    for unit in state.get("final_results") or ():
        record_id = ((unit or {}).get("metadata") or {}).get("recordId")
        ref = url_to_ref.get((unit or {}).get("block_web_url"))
        if record_id and ref:
            refs.setdefault(str(record_id), ref)
    return refs


# The same in Hindi, in Devanagari and romanised (Hinglish): whole words, as the combining-mark-aware tokeniser of
# `setup._title_tokens` splits them, so "उसमें" is one word and "us" never matches inside "status".
_REFERS_BACK_WORDS: Final = frozenset({
    "उस", "इस", "उसमें", "इसमें", "वह", "वो", "पिछला", "पिछले", "दूसरा", "दूसरे", "और", "उसके", "इसके",
    "इसका", "उसका", "इसकी", "उसकी", "उसी", "इसी", "वही", "यही", "उनके", "उनका", "उनकी", "इनके", "इनका", "यह",
    "ये", "इसको", "उसको", "ऊपर", "पहले", "पहली", "पहला",
    "woh", "wo", "vo", "us", "usme", "usmein", "isme", "ismein", "uska", "iska", "pichla", "pichhle", "doosra",
    "dusra", "aur", "isko", "usko", "ye", "yeh", "upar", "pehle", "pehli", "pehla", "wahi", "vahi", "wohi", "usi",
    "isi", "unka", "unke", "unki", "inka", "inke", "inki",
})
_REFERS_BACK_PAIRS: Final = frozenset({("uske", "baare"), ("iske", "baare")})


def _hindi_words(text: str) -> list[str]:
    import regex

    return regex.findall(r"[\p{L}\p{M}\p{N}\u200d]+", text.casefold())


def refers_back(request_text: str) -> bool:
    """Whether a request leans on the conversation ("and what about section 3?", "aur us report mein…",
    "उसमें section 3…"), in English, Hindi or Hinglish."""
    if _REFERS_BACK_RE.search(request_text):
        return True
    words = _hindi_words(request_text)
    return bool(_REFERS_BACK_WORDS.intersection(words)) or any(pair in _REFERS_BACK_PAIRS for pair in zip(words, words[1:]))


def whole_read_room(context: AgentContext | Any, placed_tokens: int, history_tokens: int | None = None) -> int | None:  # noqa: ANN401
    """What a whole-record read could use with ``placed_tokens`` in the person's message: `whole_fetch_tokens`,
    within the low-water room of the messages' budget less the history (``history_tokens``, by default what was
    seeded). None when the turn has no such budget."""
    profile = turn_profile(context)
    state = getattr(context, "tool_state", None) or {}
    room = state.get(MESSAGE_BUDGET_STATE_KEY)
    size = whole_fetch_tokens(profile.budget)
    if not profile.private or size is None or room is None:
        return None
    history = int(state.get(HISTORY_TOKENS_STATE_KEY) or 0) if history_tokens is None else history_tokens
    return max(0, min(size, _low_water(int(room)) - history - placed_tokens - _TURN_FRAMING_TOKENS))


def _low_water(room: int) -> int:
    from app.agent_loop_lib.context.watermark import LOW_WATER_FRACTION

    return int(room * (1 - LOW_WATER_FRACTION))


def history_for_read(context: AgentContext | Any, request_text: str, placed_tokens: int) -> tuple[int, int, int] | None:  # noqa: ANN401
    """How the history gives way for a server read: (tokens the history may keep, turns it always keeps, tokens of
    those turns). The read is to get `WHOLE_READ_SHARE` of `whole_fetch_tokens`; the history keeps at least the
    last exchange, the last two when the request leans on the conversation. None when the turn replays no history
    or has no budget to measure."""
    from app.agent_loop_lib.core.tokens import count_tokens
    from app.agents.chat_modes.private_history import private_history_messages

    profile = turn_profile(context)
    state = getattr(context, "tool_state", None) or {}
    room = state.get(MESSAGE_BUDGET_STATE_KEY)
    size = whole_fetch_tokens(profile.budget)
    if not fixed_tool_turn(context) or size is None or room is None:
        return None
    messages = private_history_messages(
        getattr(context, "previous_conversations", None) or [],
        history_tokens=profile.budget.history_tokens, history_low_tokens=profile.budget.history_low_tokens,
    )
    if not messages:
        return None
    keep = 2 if refers_back(request_text) else 1
    kept_tokens = count_tokens(messages[-2 * keep:])
    allowed = _low_water(int(room)) - placed_tokens - _TURN_FRAMING_TOKENS - int(size * WHOLE_READ_SHARE)
    return max(allowed, kept_tokens), keep, kept_tokens


async def shrink_history_for_read(agent: Agent | None, context: AgentContext) -> bool:
    """Reseeds a server-read turn's history within what `history_for_read` allowed (oldest turns first, the last
    exchanges kept), so the read gets its room. Returns whether it changed anything."""
    plan = context.tool_state.pop(WHOLE_READ_HISTORY_STATE_KEY, None)
    if agent is None or not plan:
        return False
    from app.agent_loop_lib.core.tokens import count_tokens
    from app.agents.chat_modes.private_history import recent_history_messages

    max_tokens, keep = plan
    profile = turn_profile(context)
    if int(context.tool_state.get(HISTORY_TOKENS_STATE_KEY) or 0) <= max_tokens:
        return False
    messages = recent_history_messages(
        context.previous_conversations or [],
        history_tokens=profile.budget.history_tokens, history_low_tokens=profile.budget.history_low_tokens,
        max_tokens=max_tokens, keep_last=keep, count=count_tokens,
    )
    await _seed(agent, context, messages)
    logger.info("history_shrunk_for_read.private", extra={"run_id": context.run_id, "messages": len(messages)})
    return True


async def restore_history(agent: Agent | None, context: AgentContext) -> None:
    """The history `seed_private_history` seeds, back after a read that did not happen."""
    if agent is not None:
        await seed_private_history(agent, context, turn_profile(context))


async def _seed(agent: Agent, context: AgentContext, messages: list[Any]) -> None:
    from app.agent_loop_lib.context.manager import ContextManager
    from app.agent_loop_lib.core.tokens import count_tokens

    manager = ContextManager()
    for message in messages:
        await manager.add(message)
    agent.seed_context(manager)
    context.tool_state[HISTORY_TOKENS_STATE_KEY] = count_tokens(messages)


def fetch_tokens_left(context: AgentContext | Any, *, whole: bool = False) -> int | None:  # noqa: ANN401
    """How many tokens one fetch_record result may use now. An ordinary read: what is left of the turn's fetch
    reserve, which the prefetched evidence never uses (`evidence_share` keeps it free). A whole-record read: up to
    `whole_fetch_tokens`, within what the low-water mark of the messages' budget (the prompt cap less the system
    prompt and tools) leaves after the history, the request and evidence placed, and earlier fetches; never less than
    the ordinary reserve. None outside a Private mode or without one."""
    profile = turn_profile(context)
    budget = profile.budget
    if not profile.private or budget.fetch_tokens is None:
        return None
    state = getattr(context, "tool_state", None) or {}
    spent = int(state.get(FETCH_SPENT_STATE_KEY) or 0)
    reserve = max(0, budget.fetch_tokens - spent)
    if not whole:
        return reserve
    left = (whole_fetch_tokens(budget) or 0) - spent
    room = state.get(MESSAGE_BUDGET_STATE_KEY)
    if room is not None:
        from app.agent_loop_lib.context.watermark import LOW_WATER_FRACTION

        # A tool result is cut to fit beside the kept messages under the context's low-water mark
        # (`budget_reduction._fitting_caps`), not the whole budget: sized past it, the read would lose its tail, the
        # "record continues" line with it.
        kept = int(int(room) * (1 - LOW_WATER_FRACTION))
        placed = int(state.get(HISTORY_TOKENS_STATE_KEY) or 0) + int(state.get(PLACED_TOKENS_STATE_KEY) or 0)
        left = min(left, kept - placed - _TURN_FRAMING_TOKENS - spent)
    return max(reserve, left, 0)


# Room for what the turn adds around the evidence and a fetch: the tool call, the message framing, the salt line.
_TURN_FRAMING_TOKENS: Final = 64
# The least evidence a turn that needs whole documents keeps when its whole-record read would take the rest: a few
# passages, so the model sees which document to read and has its id.
WHOLE_TURN_EVIDENCE_FLOOR_TOKENS: Final = 300


def evidence_share(context: AgentContext | Any, request_text: str, *, whole_read: bool = False) -> int | None:  # noqa: ANN401
    """Tokens this turn's prefetched evidence may use: the mode's evidence budget, made smaller when the messages'
    budget (the prompt cap less the system prompt and tools) cannot hold the replayed history, this request, the
    evidence and the fetch reserve. With ``whole_read`` (the server reads one record for the turn, on a fixed-tool
    profile) the share also leaves that read (`whole_fetch_tokens`) the low-water room. Evidence is what gives way,
    never history or the fetch reserve, and a smaller share is logged; the caller shows at least one passage
    (`passages_from_units`' ``first_max_tokens``)."""
    budget = turn_profile(context).budget
    state = getattr(context, "tool_state", None) or {}
    room = state.get(MESSAGE_BUDGET_STATE_KEY)
    if budget.evidence_tokens is None or room is None:
        return budget.evidence_tokens
    from app.ai_mode.tokens import estimate_tokens

    history = int(state.get(HISTORY_TOKENS_STATE_KEY) or 0)
    request = estimate_tokens(request_text)
    free = room - history - request - _TURN_FRAMING_TOKENS
    reserve = budget.fetch_tokens or 0
    share = max(0, min(budget.evidence_tokens, free - reserve))
    if whole_read and fixed_tool_turn(context):
        # The read takes the room a tool result may keep (under the low-water mark, as `fetch_tokens_left` measures
        # it); the evidence gives way, lowest-ranked passages first, down to a floor.
        from app.agent_loop_lib.context.watermark import LOW_WATER_FRACTION

        kept = int(room * (1 - LOW_WATER_FRACTION)) - history - request - _TURN_FRAMING_TOKENS
        reserve = whole_fetch_tokens(budget) or reserve
        share = min(share, max(kept - reserve, WHOLE_TURN_EVIDENCE_FLOOR_TOKENS, 0))
    if share < budget.evidence_tokens and not _measuring.get():
        logger.info("evidence.shrunk_for_prompt", extra={
            "evidence_tokens": budget.evidence_tokens, "share_tokens": share, "message_budget_tokens": room,
            "history_tokens": history, "request_tokens": request, "fetch_reserve_tokens": reserve,
        })
    return share


def fetch_chars_within(tokens: int, records: list[dict[str, Any]]) -> int:
    """The characters these records' text can use and still count within ``tokens`` by `estimate_tokens`."""
    from app.ai_mode.tokens import estimate_tokens

    sample = "".join(
        str(block.get("data") or "")
        for record in records
        for block in ((record.get("block_containers") or {}).get("blocks") or [])[:200]
        if isinstance(block, dict)
    )
    per_token = len(sample) / estimate_tokens(sample) if sample else 1.0
    # Never more than four characters a token (the estimate's own rate), and a margin for the record's framing.
    return int(tokens * min(per_token, 4.0) * 0.9)


_CUT_TO_RESERVE_NOTE: Final = "\n[record continues; cut to fit this turn's room for a read]"


def fetch_text_within(text: str, tokens: int, tail: str = "") -> str:
    """A fetch's rendered ``text``, as it is when it and ``tail`` (the notes that follow it) fit ``tokens`` by
    `estimate_tokens`; else cut at a line within them, with a fixed note. The render is sized in characters from a
    sample of the records, so a read of denser text (CJK after ASCII) is held to the reserve here."""
    from app.ai_mode.tokens import estimate_tokens

    room = tokens - estimate_tokens(tail)
    if estimate_tokens(text) <= room:
        return text
    room = max(0, room - estimate_tokens(_CUT_TO_RESERVE_NOTE))
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle]) <= room:
            low = middle
        else:
            high = middle - 1
    cut = text[:low]
    line_end = cut.rfind("\n")
    return (cut[:line_end] if line_end > 0 else cut) + _CUT_TO_RESERVE_NOTE


def note_fetch_spent(context: AgentContext | Any, text: str) -> None:  # noqa: ANN401
    """Counts a fetch_record result against the turn's evidence budget."""
    from app.ai_mode.tokens import estimate_tokens

    state = context.tool_state
    state[FETCH_SPENT_STATE_KEY] = int(state.get(FETCH_SPENT_STATE_KEY) or 0) + estimate_tokens(text)


def private_stream_text(context: AgentContext | Any, text: str, *, final: bool) -> str:  # noqa: ANN401
    """What of a streamed answer may be sent now. In a Private mode only citations of this turn's evidence, and,
    before the answer ends, only the part later text cannot turn into a link (`evidence.settled_for_stream`), so the
    live text is always a prefix of the filtered answer. Unchanged outside a Private mode."""
    if not text or not turn_profile(context).private:
        return text
    from app.agents.chat_modes.evidence import accept_turn_citations, settled_for_stream
    from app.utils.chat_helpers import CitationRefMapper

    state = getattr(context, "tool_state", None) or {}
    mapper = state.get("citation_ref_mapper") or CitationRefMapper()
    return accept_turn_citations(text if final else settled_for_stream(text), mapper, state.get(SHOWN_STATE_KEY) or ())[0]


# The note a compact-profile answer gets when it rests on part of a document it needed whole: fixed text, the only
# variables the section counts and the mode the full document needs, so it can be translated and holds no content.
PARTIAL_ANSWER_NOTE: Final = "_This answer covers only the parts of the document that were read"
_PARTIAL_NOTE_COUNTED: Final = (
    PARTIAL_ANSWER_NOTE + " ({shown} of {total} sections). A full-document answer for a long file needs {needs}._"
)
# With the record's title: an answer drawn from several documents says which one the count is of.
_PARTIAL_NOTE_NAMED: Final = (
    PARTIAL_ANSWER_NOTE + " ({shown} of {total} sections of “{title}”). A full-document answer for a long file needs"
    " {needs}._"
)
_PARTIAL_NOTE: Final = PARTIAL_ANSWER_NOTE + ". A full-document answer for a long file needs {needs}._"
# Marks that would end the note's italics or start a link inside a title.
_MARKDOWN_MARK_RE: Final = re.compile(r"([\\`*_\[\]])")
# What a full-document answer needs, by the profile the turn runs: cpu's compact needs a GPU mode, gpu_small's
# compact_plus a larger model.
# What a full-document answer needs, by mode: cpu has no GPU; gpu_small has one, but a small model.
_NEEDS: Final = {"cpu": "a GPU AI mode", "gpu_small": "a larger model"}
# The sections of the record a partial answer was read from, shown and in all, its title and its id
# (`note_partial_coverage`).
PARTIAL_COVERAGE_STATE_KEY: Final = "private_partial_coverage"
# The records a fetch read from their first section to their last (`full_records_fetched` also holds a continuation
# that reached the end, after a gap).
WHOLE_RECORD_READS_STATE_KEY: Final = "private_whole_record_reads"


def note_partial_coverage(
    context: AgentContext | Any,  # noqa: ANN401
    shown: int, total: int, title: str | None = None, record_id: str | None = None,
) -> None:
    """Records how much of the record a whole-document answer rests on, its title and its id, for the note
    (`with_partial_note`). The title is one line: a line break in it would end the note's italics."""
    context.tool_state[PARTIAL_COVERAGE_STATE_KEY] = (
        int(shown), int(total), " ".join((title or "").split()), str(record_id or ""),
    )


def answered_from_part(context: AgentContext | Any) -> bool:  # noqa: ANN401
    """Whether this turn's answer rests on part of a document it needed whole: a whole-record read stopped short, or
    the request needed whole documents, was shown parts of them, and a record shown in part was not read to its end
    since (a read of another record leaves it partial)."""
    state = getattr(context, "tool_state", None) or {}
    if state.get(PARTIAL_READ_STATE_KEY):
        return True
    read_whole = state.get("full_records_fetched") or ()
    return any(record_id not in read_whole for record_id in state.get(PARTIAL_EVIDENCE_STATE_KEY) or ())


def partial_answer_note(context: AgentContext | Any) -> str:  # noqa: ANN401
    """The fixed note: the parts read (N of M sections when known) and what a full-document answer needs."""
    state = getattr(context, "tool_state", None) or {}
    resolved = turn_profile(context).resolved
    needs = _NEEDS.get(resolved.mode if resolved is not None else "", "a larger model")
    counts = state.get(PARTIAL_COVERAGE_STATE_KEY)
    # A record read whole since its count was taken is no longer the partial one: the note names no count.
    read_since = len(counts or ()) > 3 and counts[3] and counts[3] in (state.get(WHOLE_RECORD_READS_STATE_KEY) or ())
    if counts and counts[1] > counts[0] and not read_since:
        title = counts[2] if len(counts) > 2 else ""
        if title:
            return _PARTIAL_NOTE_NAMED.format(
                shown=counts[0], total=counts[1], title=_MARKDOWN_MARK_RE.sub(r"\\\1", title), needs=needs,
            )
        return _PARTIAL_NOTE_COUNTED.format(shown=counts[0], total=counts[1], needs=needs)
    return _PARTIAL_NOTE.format(needs=needs)


def with_partial_note(context: AgentContext | Any, text: str) -> str:  # noqa: ANN401
    """``text``, with the fixed note (`partial_answer_note`) when it rests on part of a document it needed whole
    (`answered_from_part`), whatever the model wrote: only the note says what a full answer needs. Only on a
    fixed-tool Private turn; cloud and the standard profile are unchanged."""
    if not text.strip() or not fixed_tool_turn(context) or not answered_from_part(context):
        return text
    return f"{text.rstrip()}\n\n{partial_answer_note(context)}"


async def seed_private_history(agent: Agent, context: AgentContext, profile: ChatProfile) -> int:
    """Seeds the agent with the earlier turns as a Private mode replays them: questions and answers only
    (`private_history`)."""
    from app.agents.chat_modes.private_history import private_history_messages

    messages = private_history_messages(
        context.previous_conversations or [],
        history_tokens=profile.budget.history_tokens, history_low_tokens=profile.budget.history_low_tokens,
    )
    await _seed(agent, context, messages)
    logger.info(
        "history_seeded.private",
        extra={"run_id": context.run_id, "rows": len(context.previous_conversations or []), "messages": len(messages)},
    )
    return len(messages)


__all__ = [
    "FETCH_SPENT_STATE_KEY", "HISTORY_TOKENS_STATE_KEY", "MESSAGE_BUDGET_STATE_KEY", "PARTIAL_ANSWER_NOTE",
    "PARTIAL_COVERAGE_STATE_KEY", "note_partial_coverage", "partial_answer_note",
    "PARTIAL_EVIDENCE_STATE_KEY", "PARTIAL_READ_STATE_KEY", "WHOLE_RECORD_READS_STATE_KEY", "PLACED_TOKENS_STATE_KEY", "PROFILE_STATE_KEY",
    "SHOWN_STATE_KEY", "WHOLE_READ_FALLBACK_STATE_KEY", "WHOLE_READ_HISTORY_STATE_KEY", "WHOLE_READ_SHARE",
    "WHOLE_READ_TARGET_STATE_KEY", "answered_from_part", "evidence_ref_of_records", "evidence_share",
    "fetch_chars_within", "fetch_text_within", "fetch_tokens_left", "fixed_tool_turn", "history_for_read", "measuring_only",
    "note_fetch_spent",
    "private_stream_text", "record_ids_for_refs", "refers_back", "restore_history", "seed_private_history", "shown_record_ids",
    "shrink_history_for_read", "turn_profile", "whole_fetch_tokens", "whole_read_room", "with_partial_note",
]
