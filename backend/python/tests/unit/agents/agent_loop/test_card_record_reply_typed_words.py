"""A reply to a question whose options name records never gives the model the words the client typed.

Typed words can name a record (or anything else) the reader may not see. With "something else" or with no option
picked, a question of records reads as "a choice was made", on the classic path (``card_selections_text``) and on a
durable run (``card_replies``) alike. A question of plain options keeps the words the person typed.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent_loop.card_answers import (
    CHOICE_MADE_TEXT,
    SOMETHING_ELSE_ID,
    CardAnswer,
    card_choices,
    card_selections_text,
    checked_card_answers,
)
from app.agents.agent_loop.pre_run_questions import RECORD_CHOICE_QUESTION
from app.harness.assembly.card_reply import card_replies, card_reply_text

TYPED = "the Withdrawn planning memo"


def _history() -> list[dict[str, Any]]:
    payload = {"questions": [
        {"uuid": "q-rec", "question": "Which report?", "options": [
            {"id": "o1", "label": "Q3 report", "recordId": "rec-1"},
            {"id": SOMETHING_ELSE_ID, "label": "Something else", "isUserInput": True},
            {"id": "o-type", "label": "Type a title", "isUserInput": True},
        ]},
        {"uuid": "q-plain", "question": "Format?", "options": [{"id": "pdf", "label": "PDF"}]},
    ]}
    return [{"role": "user_query", "content": "Find the report"}, {
        "role": "bot_response", "content": "", "tool_results": [{
            "tool_id": "ask_1", "tool_name": "internaltools__ask_user_question", "status": "success",
            "result": json.dumps(payload),
        }],
    }]


CHOSE = f'User selections:\n1. "{RECORD_CHOICE_QUESTION}" → {CHOICE_MADE_TEXT}'


@pytest.mark.parametrize("option_ids", [(SOMETHING_ELSE_ID,), ()], ids=["something-else", "no-option"])
def test_the_classic_path_reads_a_choice_made(option_ids: tuple[str, ...]) -> None:
    answers = (CardAnswer("q-rec", option_ids, TYPED),)
    text = card_selections_text(_history(), answers, f'User selections:\n1. "Which report?" → {TYPED}')
    assert TYPED not in text
    assert text == CHOSE


@pytest.mark.parametrize("option_ids", [[SOMETHING_ELSE_ID], []], ids=["something-else", "no-option"])
def test_a_durable_run_reads_a_choice_made(option_ids: list[str]) -> None:
    run = SimpleNamespace(
        card_answers=({"questionUuid": "q-rec", "optionIds": option_ids, "text": TYPED},),
        previous_conversations=_history(), query=f'User selections:\n1. "Which report?" → {TYPED}',
    )
    assert [(r.question, r.answer) for r in card_replies(run)] == [(RECORD_CHOICE_QUESTION, CHOICE_MADE_TEXT)]
    assert card_reply_text(run) == CHOSE


def test_a_question_of_plain_options_keeps_the_typed_words() -> None:
    answers = (CardAnswer("q-plain", (), "Markdown please"),)
    assert card_selections_text(_history(), answers, "fallback") == 'User selections:\n1. "Format?" → Markdown please'


@pytest.mark.parametrize("option_ids", [(SOMETHING_ELSE_ID,), (), ("o-type",)], ids=["something-else", "no-option", "typed"])
def test_the_checked_answer_of_a_question_of_records_keeps_no_words(option_ids: tuple[str, ...]) -> None:
    kept = checked_card_answers(_history(), (CardAnswer("q-rec", option_ids, TYPED),))
    assert kept == (CardAnswer("q-rec", option_ids, None),)
    reply = {"role": "user_query", "content": f'User selections:\n1. "Which report?" → {TYPED}', "answers": [
        {"questionUuid": "q-rec", "optionIds": list(option_ids), "text": TYPED},
    ]}
    assert card_choices([*_history(), reply]) == [(CardAnswer("q-rec", option_ids, None),)]


def test_an_option_that_takes_words_on_a_question_of_records_still_says_no_words() -> None:
    text = card_selections_text(_history(), (CardAnswer("q-rec", ("o-type",), TYPED),), "fallback")
    assert TYPED not in text
    assert text == f'User selections:\n1. "{RECORD_CHOICE_QUESTION}" → Option 3'


def test_a_question_of_plain_options_keeps_its_checked_words() -> None:
    answers = (CardAnswer("q-plain", (), "Markdown please"),)
    assert checked_card_answers(_history(), answers) == answers
