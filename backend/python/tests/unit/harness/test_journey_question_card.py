"""The question journeys (deployment/e2e/journeys.py) pass only on a question the person was shown: one the run sent
back carries the same event name with ``status: error``, and must not count as asked."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

E2E = Path(__file__).resolve().parents[5] / "deployment" / "e2e"
sys.path.insert(0, str(E2E))
import journeys  # noqa: E402


def _frame(name: str, value: object, type_: str = "CUSTOM") -> SimpleNamespace:
    return SimpleNamespace(type=type_, name=name, data={"value": value})


def test_a_question_card_counts_as_asked() -> None:
    assert journeys.question_shown([_frame("notice", {}), _frame("ask_user_question", {"status": "success"})])


@pytest.mark.parametrize("frame", [
    _frame("ask_user_question", {"status": "error", "toolData": "Not asked: this request has already asked 2 times"}),
    _frame("ask_user_question", None),
    _frame("question_stored", {"status": "success"}),
    _frame("ask_user_question", {"status": "success"}, "TOOL_CALL_START"),
])
def test_a_question_nobody_saw_does_not(frame: SimpleNamespace) -> None:
    assert not journeys.question_shown([frame])


def test_the_scripted_question_is_one_the_tool_accepts() -> None:
    from app.agents.actions.internal_tools.intrim_tools import AskUserQuestionInput

    AskUserQuestionInput.model_validate(journeys.QUESTION)
