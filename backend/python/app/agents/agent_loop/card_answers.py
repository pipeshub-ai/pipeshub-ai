"""A card reply's options by id (the request's ``answers``), checked against the card it answers.

A client sends ``answers`` (``[{questionUuid, optionIds, text?}]``) beside the reply's ``User selections:`` text. The
text is still what the model reads; the ids say which option each answer was when two options share a label, and name
the question by the ``uuid`` its card gave it rather than by its wording. The ids come from the client, so they are used
only after they are checked against a card the server saved: every question uuid is one of that card's, and every
option id is one of that question's options (or the card's own "something else" / "no preference"). Anything else, and
the whole set is ignored and the reply is read from its text, as from a client that sends no ids.

When the ids check, they decide what the person chose: the reply the model is given is built from the saved card's
own question and option labels plus any words typed (``card_selections_text``), so a reply whose text names one
option and whose ids name another is read as the ids say.

No text taken from a record is read from a card or a reply: a question whose options name records (``recordId``) is
read as ``RECORD_CHOICE_QUESTION`` and its options as "Option N", whatever the saved card or the client's text says.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from app.agents.agent_loop.parked_turn import ASK_USER_QUESTION_RESUME_PREFIX

#: The one question a card of records asks, as it is stored and shown (Node's ``RECORD_CHOICE_QUESTION``).
RECORD_CHOICE_QUESTION = "Several documents match. Which one should I use?"


def record_option_label(number: int) -> str:
    """An option of a card of records, by its place on the card (1-based)."""
    return f"Option {number}"


# The card's own choices, which no option of the card names (the web card's ids for them).
SOMETHING_ELSE_ID = "__something_else__"
NO_PREFERENCE_ID = "__no_preference__"
_CARD_CHOICES = frozenset({SOMETHING_ELSE_ID, NO_PREFERENCE_ID})
# What the card sends for a question the person skipped (``grounding.SKIPPED_ANSWER``).
NO_PREFERENCE_TEXT = "[No preference]"
# The request's own bounds (Node `cardAnswersSchema`), held again here for a caller that is not Node.
_MAX_ANSWERS = 12
_MAX_OPTIONS = 8
_MAX_ID_CHARS = 128
_MAX_UUID_CHARS = 64
_MAX_TEXT_CHARS = 2000

#: What a reply says of a pick that cannot be read as an option.
CHOICE_MADE_TEXT = "a choice was made"


def is_record_question(question: Any) -> bool:  # noqa: ANN401 - a stored card question
    """A question whose options name records: read only in its neutral form."""
    # A ``recordId`` of any value counts: one that is not a record id still marks the option as a record's.
    return isinstance(question, Mapping) and any(
        isinstance(o, Mapping) and "recordId" in o for o in question.get("options") or []
    )


@dataclass(frozen=True)
class CardAnswer:
    """One question's answer: the question's ``uuid``, the option ids picked, and any words the person typed."""

    question_uuid: str
    option_ids: tuple[str, ...]
    text: str | None = None


def parse_card_answers(raw: Any) -> tuple[CardAnswer, ...]:  # noqa: ANN401 - request JSON
    """The request's ``answers`` as typed answers; any malformed item, and the result is empty (the text is read)."""
    if not isinstance(raw, list) or not 0 < len(raw) <= _MAX_ANSWERS:
        return ()
    parsed: list[CardAnswer] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return ()
        uuid, ids, text = item.get("questionUuid"), item.get("optionIds"), item.get("text")
        if not isinstance(uuid, str) or not 0 < len(uuid) <= _MAX_UUID_CHARS:
            return ()
        if not isinstance(ids, list) or len(ids) > _MAX_OPTIONS:
            return ()
        if not all(isinstance(i, str) and 0 < len(i) <= _MAX_ID_CHARS for i in ids):
            return ()
        if text is not None and not (isinstance(text, str) and len(text) <= _MAX_TEXT_CHARS):
            return ()
        parsed.append(CardAnswer(uuid, tuple(ids), text))
    if len({a.question_uuid for a in parsed}) != len(parsed):
        return ()
    return tuple(parsed)


def _payloads(value: Any) -> Iterable[Mapping[str, Any]]:  # noqa: ANN401 - a stored tool result
    """Card payloads (``{questions: [...]}``) in a tool row's result, parsed when it is JSON text."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return
    if isinstance(value, Mapping) and isinstance(value.get("questions"), list):
        yield value


def card_questions(payload: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    """A card's questions by ``uuid``, each with the ids of its options."""
    out: dict[str, frozenset[str]] = {}
    for question in payload.get("questions") or []:
        if not isinstance(question, Mapping) or not isinstance(question.get("uuid"), str):
            continue
        out[question["uuid"]] = frozenset(
            o["id"] for o in question.get("options") or [] if isinstance(o, Mapping) and isinstance(o.get("id"), str)
        )
    return out


def turn_card_questions(turn: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    """The questions the cards of one saved bot turn asked, by ``uuid``."""
    out: dict[str, frozenset[str]] = {}
    for row in turn.get("tool_results") or []:
        if isinstance(row, Mapping) and "ask_user_question" in str(row.get("tool_name") or "") and row.get("status") != "error":
            for payload in _payloads(row.get("result")):
                out.update(card_questions(payload))
    return out


def turn_record_questions(turn: Mapping[str, Any]) -> frozenset[str]:
    """The uuids of the questions of records the cards of one saved bot turn asked."""
    return frozenset(
        question["uuid"]
        for row in turn.get("tool_results") or []
        if isinstance(row, Mapping) and "ask_user_question" in str(row.get("tool_name") or "") and row.get("status") != "error"
        for payload in _payloads(row.get("result"))
        for question in payload.get("questions") or []
        if is_record_question(question) and isinstance(question.get("uuid"), str)
    )


def card_question_details(
    previous_conversations: Sequence[Mapping[str, Any]] | None,
) -> dict[str, tuple[str, dict[str, str], frozenset[str]]]:
    """Every question the cards of the saved history asked, by ``uuid``: its text, its options' labels by id and the
    ids of the options that take words the person types (``isUserInput``)."""
    out: dict[str, tuple[str, dict[str, str], frozenset[str]]] = {}
    for turn in previous_conversations or []:
        if not isinstance(turn, Mapping) or turn.get("role") != "bot_response":
            continue
        for row in turn.get("tool_results") or []:
            if not (isinstance(row, Mapping) and "ask_user_question" in str(row.get("tool_name") or "")):
                continue
            if row.get("status") == "error":
                continue
            for payload in _payloads(row.get("result")):
                for question in payload.get("questions") or []:
                    if not isinstance(question, Mapping) or not isinstance(question.get("uuid"), str):
                        continue
                    if is_record_question(question):
                        out[question["uuid"]] = (RECORD_CHOICE_QUESTION, {
                            o["id"]: record_option_label(n)
                            for n, o in enumerate(question.get("options") or [], 1)
                            if isinstance(o, Mapping) and isinstance(o.get("id"), str)
                        }, frozenset())
                        continue
                    labels = {
                        o["id"]: str(o.get("label") or "")
                        for o in question.get("options") or []
                        if isinstance(o, Mapping) and isinstance(o.get("id"), str)
                    }
                    typed = frozenset(
                        o["id"] for o in question.get("options") or []
                        if isinstance(o, Mapping) and isinstance(o.get("id"), str) and o.get("isUserInput") is True
                    )
                    out[question["uuid"]] = (str(question.get("question") or ""), labels, typed)
    return out


def answered_words(
    labels: Mapping[str, str], option_ids: Iterable[Any], text: Any = None,  # noqa: ANN401
    typed_options: Iterable[str] = (),
) -> str:
    """What one question's answer says, from the saved card's labels for the ids picked and the words typed (a typed
    text the labels already say is not repeated). Words typed count only where the card takes them: beside "something
    else", an option that takes typed words (``typed_options``), or with no option picked; beside any other option the
    ids alone say what was chosen. Typed words stay on one line, so they cannot read as another answer. Empty when
    nothing is said."""
    ids = [str(option_id) for option_id in option_ids]
    takes_words = not ids or SOMETHING_ELSE_ID in ids or bool(set(ids) & set(typed_options))
    words: list[str] = []
    for option_id in ids:
        if option_id == NO_PREFERENCE_ID:
            words.append(NO_PREFERENCE_TEXT)
        elif option_id == SOMETHING_ELSE_ID:
            continue
        elif labels.get(str(option_id)):
            words.append(labels[str(option_id)])
    typed = " ".join(str(text or "").split()) if takes_words else ""
    if typed and typed not in words:
        words.append(typed)
    return ", ".join(words)


def question_answer(
    saved: tuple[str, Mapping[str, str], frozenset[str]], option_ids: Iterable[Any], text: Any = None,  # noqa: ANN401
) -> str:
    """What one answer says, given its question as ``card_question_details`` saved it. A question of records takes no
    typed words (they may name a record): its answer is the options picked by number, else that a choice was made."""
    question, labels, typed = saved
    if question == RECORD_CHOICE_QUESTION:
        return answered_words(labels, option_ids) or CHOICE_MADE_TEXT
    return answered_words(labels, option_ids, text, typed)


def card_selections_text(
    previous_conversations: Sequence[Mapping[str, Any]] | None, answers: Sequence[CardAnswer], fallback: str,
) -> str:
    """The reply as ``User selections:`` lines built from ``answers`` (already checked against the saved cards) and those
    cards' own questions and labels, so the ids decide what was chosen. ``fallback`` (the client's text) when no
    answer says anything."""
    saved = card_question_details(previous_conversations)
    lines: list[str] = []
    for answer in answers:
        question = saved.get(answer.question_uuid, ("", {}, frozenset()))
        said = question_answer(question, answer.option_ids, answer.text)
        if said:
            lines.append(f'{len(lines) + 1}. "{question[0]}" → {said}')
    if not lines:
        # After a card of records the client's `User selections:` text may name a record: it is never read.
        if fallback.lstrip().startswith(ASK_USER_QUESTION_RESUME_PREFIX) and any(
            question == RECORD_CHOICE_QUESTION for question, _, _ in saved.values()
        ):
            return f'{ASK_USER_QUESTION_RESUME_PREFIX}\n1. "{RECORD_CHOICE_QUESTION}" → {CHOICE_MADE_TEXT}'
        return fallback
    return f"{ASK_USER_QUESTION_RESUME_PREFIX}\n" + "\n".join(lines)


def checked_against(
    answers: Sequence[CardAnswer], questions: Mapping[str, frozenset[str]], records: Collection[str] = (),
) -> tuple[CardAnswer, ...]:
    """``answers`` when every one names a question of ``questions`` and only that question's options, and no question
    twice (as ``parse_card_answers`` and Node's ``checkedCardAnswers`` refuse); else empty. An answer to a question of
    ``records`` (one whose options name records) keeps no typed words: they may name one."""
    if not answers or len({a.question_uuid for a in answers}) != len(answers):
        return ()
    for answer in answers:
        options = questions.get(answer.question_uuid)
        if options is None or not set(answer.option_ids) <= options | _CARD_CHOICES:
            return ()
    return tuple(replace(a, text=None) if a.question_uuid in records else a for a in answers)


def checked_card_answers(
    previous_conversations: Sequence[Mapping[str, Any]] | None, answers: Sequence[CardAnswer],
) -> tuple[CardAnswer, ...]:
    """``answers`` checked against the cards the saved history showed (the reply answers one of them)."""
    questions: dict[str, frozenset[str]] = {}
    records: set[str] = set()
    for turn in previous_conversations or []:
        if isinstance(turn, Mapping) and turn.get("role") == "bot_response":
            questions.update(turn_card_questions(turn))
            records |= turn_record_questions(turn)
    return checked_against(answers, questions, records)


def turn_showed_card(turn: Any) -> bool:  # noqa: ANN401 - a saved history turn
    """A saved bot turn that put a question card in front of the user; a failed call showed none."""
    return isinstance(turn, Mapping) and turn.get("role") == "bot_response" and any(
        isinstance(row, Mapping)
        and "ask_user_question" in str(row.get("tool_name") or "")
        and row.get("status") != "error"
        for row in turn.get("tool_results") or []
    )


def answers_a_card(previous_conversations: Sequence[Mapping[str, Any]] | None, content: Any) -> bool:  # noqa: ANN401
    """Whether a user message with this ``content``, sent after ``previous_conversations``, replies to a card: it was
    typed right after a turn that showed one, or it is the tapped ``User selections:`` text and a card was shown
    before it. Option ids on any other message are not a card reply's and are never read as one."""
    turns = list(previous_conversations or [])
    if isinstance(content, str) and content.lstrip().startswith(ASK_USER_QUESTION_RESUME_PREFIX):
        return any(turn_showed_card(turn) for turn in turns)
    return bool(turns) and turn_showed_card(turns[-1])


def card_choices(previous_conversations: Sequence[Mapping[str, Any]] | None) -> list[tuple[CardAnswer, ...]]:
    """Every card reply in the saved history whose ids check against a card shown before it, oldest first.

    For a caller that needs what the person chose earlier in the conversation, by id. A message that is not a reply to
    a card never counts, whatever ids it carries. A reply whose ids do not check (or that carries none) is left out:
    its text is all there is to go on."""
    turns = list(previous_conversations or [])
    shown: dict[str, frozenset[str]] = {}
    records: set[str] = set()
    choices: list[tuple[CardAnswer, ...]] = []
    for index, turn in enumerate(turns):
        if not isinstance(turn, Mapping):
            continue
        if turn.get("role") == "bot_response":
            shown.update(turn_card_questions(turn))
            records |= turn_record_questions(turn)
        elif turn.get("role") == "user_query" and answers_a_card(turns[:index], turn.get("content")):
            checked = checked_against(parse_card_answers(turn.get("answers")), shown, records)
            if checked:
                choices.append(checked)
    return choices


def answer_uuids(answers: Sequence[CardAnswer]) -> set[str]:
    """The question uuids a set of answers names."""
    return {a.question_uuid for a in answers}


def asked_uuids(*values: Any) -> set[str]:  # noqa: ANN401 - tool call arguments or results
    """The question uuids in an ask_user_question call's result (the card payload), parsed or as JSON."""
    found: set[str] = set()
    for value in values:
        for payload in _payloads(value):
            found |= set(card_questions(payload))
    return found
