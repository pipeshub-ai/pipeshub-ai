"""Question card options: a card the model asks keeps today's shape byte for byte (ids from labels, at most 4
options, no ``kind``); a card the server builds (``supplied_question_payload``) carries the option ids and kinds
it supplies, so two options with the same label stay apart, and is held to the server's own limits."""

from __future__ import annotations

import json
import re

import pytest

from app.agents.actions.internal_tools.intrim_tools import (
    _ASK_USER_QUESTION_MAX_OPTIONS,
    ASK_USER_QUESTION_MAX_QUESTIONS,
    SUPPLIED_MAX_OPTIONS,
    AskUserQuestionInput,
    question_payload,
    supplied_question_payload,
)

_UUID = re.compile(r'"uuid": "[0-9a-f-]{36}"')


def _model_card() -> dict:
    parsed = AskUserQuestionInput.model_validate({
        "user_intent": "file the bug",
        "questions": [{"question": "Which project?", "header": "Project", "options": ["Platform", "Mobile app"]}],
    })
    return question_payload(parsed.user_intent, parsed.questions)


def test_a_model_card_is_byte_identical_to_today() -> None:
    golden = (
        '{"name": "ask_user_question", "userIntent": "file the bug", "questions": [{"uuid": "U", "question": '
        '"Which project?", "options": [{"id": "opt_platform", "label": "Platform", "isUserInput": false}, '
        '{"id": "opt_mobile_app", "label": "Mobile app", "isUserInput": false}], "multiSelect": false, '
        '"header": "Project"}]}'
    )
    assert _UUID.sub('"uuid": "U"', json.dumps(_model_card())) == golden


def test_a_model_card_still_offers_at_most_four_options() -> None:
    assert _ASK_USER_QUESTION_MAX_OPTIONS == 4
    with pytest.raises(ValueError):
        AskUserQuestionInput.model_validate({
            "user_intent": "x", "questions": [{"question": "Q?", "options": ["a", "b", "c", "d", "e"]}],
        })


def test_a_supplied_card_uses_its_ids_and_kinds_and_keeps_same_labels_apart() -> None:
    card = supplied_question_payload("find the policy", [{
        "question": "Which document should I use?", "header": "Document",
        "options": [
            {"id": "rec-1", "kind": "record", "label": "Leave policy"},
            {"id": "rec-2", "kind": "record", "label": "Leave policy", "description": "updated"},
            {"id": "current", "label": "Use the newest"},
        ],
    }])
    (question,) = card["questions"]
    assert [o["id"] for o in question["options"]] == ["rec-1", "rec-2", "current"]
    assert [o.get("kind") for o in question["options"]] == ["record", "record", None]
    assert question["options"][1]["description"] == "updated"
    assert card["name"] == "ask_user_question" and question["uuid"]


@pytest.mark.parametrize(("questions", "why"), [
    ([], "no question"),
    ([{"question": "Q?", "options": [{"id": f"o{i}", "label": "x"} for i in range(SUPPLIED_MAX_OPTIONS + 1)]}], "too many"),
    ([{"question": "Q?", "options": []}], "no option"),
    ([{"question": "Q?", "options": [{"id": "a", "label": "x"}, {"id": "a", "label": "y"}]}], "same id twice"),
    ([{"question": "Q?", "options": [{"label": "x"}]}], "no id"),
    ([{"question": "Q?", "options": [{"id": "a", "label": " "}]}], "no label"),
    ([{"question": "Q?", "options": [{"id": "a", "label": "x", "kind": "Record Kind"}]}], "kind not a name"),
    ([{"question": " ", "options": [{"id": "a", "label": "x"}]}], "no text"),
    ([{"question": "Q?", "options": [{"id": "a", "label": "x", "recordId": ""}]}], "empty record id"),
    ([{"question": "Q?", "options": [{"id": "a", "label": "x", "recordId": 7}]}], "record id not a string"),
    ([{"question": "Q?", "options": [{"id": "a", "label": "x"}]}] * (ASK_USER_QUESTION_MAX_QUESTIONS + 1), "too many questions"),
])
def test_a_supplied_card_outside_the_server_limits_is_refused(questions: list, why: str) -> None:
    with pytest.raises(ValueError):
        supplied_question_payload("x", questions)


def test_a_supplied_option_that_is_a_record_names_it() -> None:
    card = supplied_question_payload("find the policy", [{
        "question": "Which document should I use?",
        "options": [{"id": "rec-1", "kind": "record", "label": "Leave policy", "recordId": "rec-1"}, {"id": "current", "label": "Newest"}],
    }])
    options = card["questions"][0]["options"]
    assert options[0]["recordId"] == "rec-1"
    assert "recordId" not in options[1]


def test_a_model_card_never_names_a_record() -> None:
    assert "recordId" not in json.dumps(_model_card())
