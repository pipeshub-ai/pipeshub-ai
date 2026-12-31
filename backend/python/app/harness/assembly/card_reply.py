"""A card reply as a durable run reads it: by the question's ``uuid`` and the option ids, with the text as the fallback.

A client sends the reply's ids (``cardAnswers``) beside its ``User selections:`` text. The run keeps the ids only once
they check against a card the saved history showed (``RunContext.card_answers``); then each answer is the saved card's
own question and the labels of the options with those ids, so two questions with the same wording, or two options with
the same label, are told apart by id. Without checked ids (a client that sent none, or ids that did not check) the
reply is read from its text, as before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from app.agents.agent_loop.card_answers import card_question_details, question_answer

if TYPE_CHECKING:
    from app.harness.assembly.context import RunContext

_ANSWER_LINE: Final = re.compile(r'^\s*\d+\.\s*"(.*)"\s*→\s*(.*)$', re.MULTILINE)


@dataclass(frozen=True)
class CardReply:
    """One answered question: its card ``uuid`` (``None`` when read from the text), its words and the answer."""

    uuid: str | None
    question: str
    answer: str


def card_replies(run: RunContext) -> tuple[CardReply, ...]:
    """The reply's answers: from the checked ids when there are some, else from the text."""
    if getattr(run, "card_answers", ()):
        saved = card_question_details(run.previous_conversations)
        replies: list[CardReply] = []
        for item in run.card_answers:
            uuid = str(item["questionUuid"])
            question = saved.get(uuid, ("", {}, frozenset()))
            said = question_answer(question, item.get("optionIds") or [], item.get("text"))  # type: ignore[arg-type]
            if said:
                replies.append(CardReply(uuid, question[0], said))
        return tuple(replies)
    return tuple(
        CardReply(None, question, answer.strip()) for question, answer in _ANSWER_LINE.findall(run.query or "") if answer.strip()
    )


def card_reply_text(run: RunContext) -> str:
    """The reply as ``User selections:`` lines, from the checked ids when there are some (else the run's own text)."""
    if not getattr(run, "card_answers", ()):
        return run.query
    replies = card_replies(run)
    if not replies:
        return run.query
    lines = "\n".join(f'{i}. "{r.question}" → {r.answer}' for i, r in enumerate(replies, 1))
    return f"User selections:\n{lines}"


def card_reply_query_fields(run: RunContext) -> dict[str, object]:
    """The request fields that carry the reply's checked ids and the admission's open-card decision into the loop
    state (``card_answers``, ``open_card_reply``): every environment a run builds passes both, or the loop reads the
    reply from its text alone and the ids the run checked are lost."""
    return {"answers": list(run.card_answers) or None, "openCardReply": run.open_card_reply}


def card_answer_texts(run: RunContext) -> dict[str, str]:
    """The answers by ``question_key`` of their question: what a job handed the reply answers from."""
    from harness_core.gateway.asking import question_key

    return {question_key(r.question): r.answer for r in card_replies(run) if r.question}
