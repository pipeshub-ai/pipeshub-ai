"""Earlier turns of a Private-mode chat, as the model receives them.

Only questions and answers are replayed, as Node's history gives them less the answers' citations
(`evidence.replayable_answer`: an earlier turn's links are no valid citation now, and a model copies their form). Node's per-viewer filter has already
decided which answers this sender may be given (an answer a reader may not see arrives emptied or left out), and that
filter is the only source of history: nothing here widens it. Nothing else of an earlier turn is replayed: no
evidence, tool calls or results, attachment text or notes. Each turn's evidence is retrieved again for the person
asking now (`evidence.py`).

Compaction keeps the sent prefix stable. While the replayed turns fit `history_tokens` nothing changes and the prompt
only grows; once they pass it, whole oldest turns are dropped until they fit `history_low_tokens`. Which turns are kept
follows from the conversation alone (it is replayed from its first turn), so every request of the conversation sees
the same cut until the next one. No model is called.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.core.messages import AssistantMessage, Message, UserMessage
from app.agents.chat_modes.evidence import replayable_answer
from app.ai_mode.tokens import estimate_tokens
from app.modules.agents.qna.turn_outcome import UNANSWERED_ANSWER, replayed_answer

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence


def turn_message(words: str, evidence: str) -> str:
    """The user message of the current turn: the person's words, then its evidence. It is `goal.request_text()`
    with the evidence as the attachment text."""
    return f"{words}\n\n{evidence}" if evidence else words


@dataclass(frozen=True)
class _Turn:
    question: str
    answer: str

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.question) + estimate_tokens(self.answer)


def _turns(previous_conversations: Sequence[Mapping[str, Any]]) -> list[_Turn]:
    turns: list[_Turn] = []
    open_question: str | None = None
    for row in previous_conversations:
        role = row.get("role")
        content = str(row.get("content") or "").strip()
        if role == "user_query" and content:
            if open_question is not None:
                turns.append(_Turn(open_question, UNANSWERED_ANSWER))
            open_question = content
        elif role == "bot_response" and open_question is not None:
            answer = replayed_answer(replayable_answer(content), row.get("status"))
            turns.append(_Turn(open_question, answer or UNANSWERED_ANSWER))
            open_question = None
        # Every other row (a note, a quote, tool results on a row) is not replayed in a Private mode.
    if open_question is not None:
        turns.append(_Turn(open_question, UNANSWERED_ANSWER))
    return turns


def kept_from(turns: Sequence[_Turn], high: int | None, low: int | None) -> int:
    """The index of the oldest turn kept: replayed from the first turn, a cut fires only when the kept turns pass
    ``high``, and then drops whole oldest turns until they fit ``low``."""
    if high is None:
        return 0
    low = high if low is None else min(low, high)
    start = 0
    total = 0
    for i, turn in enumerate(turns):
        total += turn.tokens
        if total > high:
            while start <= i and total > low:
                total -= turns[start].tokens
                start += 1
    return start


def private_history_messages(
    previous_conversations: Sequence[Mapping[str, Any]],
    *,
    history_tokens: int | None,
    history_low_tokens: int | None,
) -> list[Message]:
    turns = _turns(previous_conversations)
    messages: list[Message] = []
    # Pinned: this compaction is the only rule that removes an earlier turn, so no per-call context layer may.
    for turn in turns[kept_from(turns, history_tokens, history_low_tokens):]:
        messages.append(UserMessage(content=turn.question, pinned=True))
        messages.append(AssistantMessage(content=turn.answer, pinned=True))
    return messages


def recent_history_messages(
    previous_conversations: Sequence[Mapping[str, Any]],
    *,
    history_tokens: int | None,
    history_low_tokens: int | None,
    max_tokens: int,
    keep_last: int,
    count: Callable[[list[Message]], int],
) -> list[Message]:
    """The replayed history (`private_history_messages`) cut to ``max_tokens`` by ``count``: oldest turns dropped
    first, the last ``keep_last`` turns always kept whole. For a turn whose evidence needs the room (a whole-record
    read); every other turn replays `private_history_messages` unchanged."""
    messages = private_history_messages(
        previous_conversations, history_tokens=history_tokens, history_low_tokens=history_low_tokens,
    )
    floor = max(0, len(messages) - 2 * keep_last)
    start = 0
    while start < floor and count(messages[start:]) > max_tokens:
        start += 2
    return messages[start:]


__all__ = ["kept_from", "private_history_messages", "recent_history_messages", "turn_message"]
