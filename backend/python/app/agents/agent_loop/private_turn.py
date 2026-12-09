"""The agent loop's side of a Private-mode chat turn: the profile the turn was built with, the earlier turns it
replays, and the records it showed this asker.

The route puts the turn's `ChatProfile` in the tool state (`PROFILE_STATE_KEY`); with none there the turn is a
cloud turn and nothing here changes it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from app.agents.chat_modes.private_mode import CLOUD_PROFILE, ChatProfile

if TYPE_CHECKING:
    from app.agent_loop_lib.agent import Agent
    from app.agents.agent_loop.context import AgentContext

logger = logging.getLogger(__name__)

PROFILE_STATE_KEY: Final = "chat_profile"
# This turn's passages (`evidence.ShownPassage`).
SHOWN_STATE_KEY: Final = "private_evidence"
# Tokens this turn's fetch_record results have used.
FETCH_SPENT_STATE_KEY: Final = "private_fetch_spent"
# The messages' budget of this turn's model calls (the prompt cap less the system prompt and tools), and the tokens
# of the earlier turns replayed into it.
MESSAGE_BUDGET_STATE_KEY: Final = "private_message_budget"
HISTORY_TOKENS_STATE_KEY: Final = "private_history_tokens"


def turn_profile(context: AgentContext | Any) -> ChatProfile:  # noqa: ANN401 - an AgentContext or a stand-in
    state = getattr(context, "tool_state", None) or {}
    profile = state.get(PROFILE_STATE_KEY) if isinstance(state, dict) else None
    return profile if isinstance(profile, ChatProfile) else CLOUD_PROFILE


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
    return frozenset(ids)


def fetch_tokens_left(context: AgentContext | Any) -> int | None:  # noqa: ANN401
    """How many tokens one fetch_record result may use now: what is left of the turn's fetch reserve, which the
    prefetched evidence never uses (`evidence_share` keeps it free). None outside a Private mode or without one."""
    profile = turn_profile(context)
    budget = profile.budget
    if not profile.private or budget.fetch_tokens is None:
        return None
    state = getattr(context, "tool_state", None) or {}
    return max(0, budget.fetch_tokens - int(state.get(FETCH_SPENT_STATE_KEY) or 0))


# Room for what the turn adds around the evidence and a fetch: the tool call, the message framing, the salt line.
_TURN_FRAMING_TOKENS: Final = 64


def evidence_share(context: AgentContext | Any, request_text: str) -> int | None:  # noqa: ANN401
    """Tokens this turn's prefetched evidence may use: the mode's evidence budget, made smaller when the messages'
    budget (the prompt cap less the system prompt and tools) cannot hold the replayed history, this request, the
    evidence and the fetch reserve. Evidence is what gives way, never history or the fetch reserve, and a smaller
    share is logged."""
    budget = turn_profile(context).budget
    state = getattr(context, "tool_state", None) or {}
    room = state.get(MESSAGE_BUDGET_STATE_KEY)
    if budget.evidence_tokens is None or room is None:
        return budget.evidence_tokens
    from app.ai_mode.tokens import estimate_tokens

    history = int(state.get(HISTORY_TOKENS_STATE_KEY) or 0)
    request = estimate_tokens(request_text)
    reserve = budget.fetch_tokens or 0
    share = max(0, min(budget.evidence_tokens, room - history - request - reserve - _TURN_FRAMING_TOKENS))
    if share < budget.evidence_tokens:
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


async def seed_private_history(agent: Agent, context: AgentContext, profile: ChatProfile) -> int:
    """Seeds the agent with the earlier turns as a Private mode replays them: questions and answers only
    (`private_history`)."""
    from app.agent_loop_lib.context.manager import ContextManager
    from app.agents.chat_modes.private_history import private_history_messages

    messages = private_history_messages(
        context.previous_conversations or [],
        history_tokens=profile.budget.history_tokens, history_low_tokens=profile.budget.history_low_tokens,
    )
    from app.agent_loop_lib.core.tokens import count_tokens

    manager = ContextManager()
    for message in messages:
        await manager.add(message)
    agent.seed_context(manager)
    context.tool_state[HISTORY_TOKENS_STATE_KEY] = count_tokens(messages)
    logger.info(
        "history_seeded.private",
        extra={"run_id": context.run_id, "rows": len(context.previous_conversations or []), "messages": len(messages)},
    )
    return len(messages)


__all__ = [
    "FETCH_SPENT_STATE_KEY", "HISTORY_TOKENS_STATE_KEY", "MESSAGE_BUDGET_STATE_KEY", "PROFILE_STATE_KEY", "SHOWN_STATE_KEY",
    "evidence_share", "fetch_chars_within", "fetch_text_within", "fetch_tokens_left", "note_fetch_spent", "private_stream_text",
    "seed_private_history", "shown_record_ids", "turn_profile",
]
