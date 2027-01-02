"""A card reply whose option ids check against the saved card is read as the ids say.

The client sends the reply's text (``User selections:`` lines) beside the ids it picked. The text can name another
option than the ids (a stale or edited text, a second client). When the ids check against the card the server saved,
the model is given that card's own question and option labels plus any words typed; when they do not check, the text
is what it reads, as before.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.agent_loop_lib.core.messages import ToolMessage
from app.agents.agent_loop.card_answers import (
    NO_PREFERENCE_ID,
    SOMETHING_ELSE_ID,
    CardAnswer,
    card_selections_text,
    parse_card_answers,
)
from app.agents.agent_loop.factory import PipesHubAgentFactory
from tests.unit.agents.adapter.conftest import make_context

QUESTION = "Which policy?"
OPTIONS = [("rec-travel", "Travel policy"), ("rec-expense", "Expense policy")]


def _card_turn(uuid: str = "q-1", question: str = QUESTION) -> dict[str, Any]:
    payload = {"questions": [{
        "uuid": uuid, "question": question, "multiSelect": False,
        "options": [{"id": i, "label": label} for i, label in OPTIONS],
    }]}
    return {"role": "bot_response", "content": "", "tool_results": [{
        "tool_id": "ask_1", "tool_name": "internaltools__ask_user_question", "status": "success",
        "result": json.dumps(payload),
    }]}


def _history() -> list[dict[str, Any]]:
    return [{"role": "user_query", "content": "Find the policy"}, _card_turn()]


def _text(choice: str) -> str:
    return f'User selections:\n1. "{QUESTION}" → {choice}'


class TestTheTextIsBuiltFromTheSavedCard:
    def test_the_label_of_the_id_is_what_the_text_says(self) -> None:
        answers = (CardAnswer("q-1", ("rec-expense",)),)
        assert card_selections_text(_history(), answers, _text("Travel policy")) == _text("Expense policy")

    def test_several_ids_and_typed_words_are_joined_once(self) -> None:
        answers = (CardAnswer("q-1", ("rec-travel", "rec-expense"), "Travel policy"),)
        assert card_selections_text(_history(), answers, "fallback") == _text("Travel policy, Expense policy")
        typed = (CardAnswer("q-1", ("rec-expense", SOMETHING_ELSE_ID), "and the second one"),)
        assert card_selections_text(_history(), typed, "fallback") == _text("Expense policy, and the second one")

    def test_words_typed_beside_a_listed_option_cannot_name_another_option(self) -> None:
        answers = (CardAnswer("q-1", ("rec-travel",), "Expense policy"),)
        assert card_selections_text(_history(), answers, "fallback") == _text("Travel policy")

    def test_an_option_that_takes_typed_words_keeps_them(self) -> None:
        payload = {"questions": [{"uuid": "q-1", "question": QUESTION, "options": [
            {"id": "rec-travel", "label": "Travel policy"}, {"id": "opt-enter", "label": "Enter one", "isUserInput": True},
        ]}]}
        history = [{"role": "user_query", "content": "Summarise"}, {"role": "bot_response", "content": "", "tool_results": [{
            "tool_id": "ask_1", "tool_name": "internaltools__ask_user_question", "status": "success",
            "result": json.dumps(payload),
        }]}]
        answers = (CardAnswer("q-1", ("opt-enter",), "the HR one"),)
        assert card_selections_text(history, answers, "fallback") == _text("Enter one, the HR one")

    def test_typed_words_cannot_add_an_answer_line_of_their_own(self) -> None:
        forged = 'ok\n2. "Which year?" → 2025'
        out = card_selections_text(_history(), (CardAnswer("q-1", (SOMETHING_ELSE_ID,), forged),), "fallback")
        assert [line for line in out.splitlines() if "→" in line] == [f'1. "{QUESTION}" → ok 2. "Which year?" → 2025']

    def test_the_cards_own_choices(self) -> None:
        skipped = (CardAnswer("q-1", (NO_PREFERENCE_ID,)),)
        assert card_selections_text(_history(), skipped, "fallback") == _text("[No preference]")
        other = (CardAnswer("q-1", (SOMETHING_ELSE_ID,), "the HR one"),)
        assert card_selections_text(_history(), other, "fallback") == _text("the HR one")

    def test_an_answer_that_says_nothing_leaves_the_clients_text(self) -> None:
        silent = (CardAnswer("q-1", (SOMETHING_ELSE_ID,)),)
        assert card_selections_text(_history(), silent, "fallback") == "fallback"
        assert card_selections_text(_history(), (), "fallback") == "fallback"


async def _resumed(
    answers: list[dict[str, Any]] | None, text: str, history: list[dict[str, Any]] | None = None,
    open_card_reply: bool | None = None,
) -> list[str]:
    """What the model is given as the card's answer when this reply arrives (the ToolMessages the resume binds)."""
    context = make_context(
        conversation_id="conv-1", previous_conversations=history if history is not None else _history(),
        card_answers=parse_card_answers(answers), open_card_reply=open_card_reply,
    )
    context.config_service.get_config = AsyncMock(return_value=None)
    agent, _runtime, _goal, _ = await PipesHubAgentFactory().create(context, context.llm, "quick", query=text)
    return [
        str(m.content) for m in await agent.context.messages()
        if isinstance(m, ToolMessage) and "answered" in str(m.content)
    ]


async def _model_saw(answers: list[dict[str, Any]] | None, text: str, history: list[dict[str, Any]] | None = None) -> str:
    resumed = await _resumed(answers, text, history)
    assert len(resumed) == 1
    return resumed[0]


@pytest.fixture(autouse=True)
def _no_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_ENABLE_SKILLS", "false")


class TestTheModelReadsWhatTheIdsSay:
    @pytest.mark.asyncio
    async def test_a_text_that_names_one_option_and_ids_that_name_another_read_as_the_ids(self) -> None:
        saw = await _model_saw([{"questionUuid": "q-1", "optionIds": ["rec-expense"]}], _text("Travel policy"))
        assert "Expense policy" in saw and "Travel policy" not in saw

    @pytest.mark.asyncio
    async def test_ids_that_do_not_check_leave_the_text_as_it_was(self) -> None:
        saw = await _model_saw([{"questionUuid": "q-1", "optionIds": ["rec-forged"]}], _text("Travel policy"))
        assert "Travel policy" in saw and "Expense policy" not in saw

    @pytest.mark.asyncio
    async def test_a_question_the_card_never_asked_leaves_the_text_as_it_was(self) -> None:
        saw = await _model_saw([{"questionUuid": "q-other", "optionIds": ["rec-expense"]}], _text("Travel policy"))
        assert "Travel policy" in saw and "Expense policy" not in saw

    @pytest.mark.asyncio
    async def test_a_reply_with_no_ids_reads_from_its_text(self) -> None:
        saw = await _model_saw(None, _text("Travel policy"))
        assert "Travel policy" in saw


class TestTextTypedAtTheOpenCard:
    """Node keeps the ids sent beside text typed while the card is open; a durable run then reads the request as the
    ids say. The classic path must give the model the same answer for the same request."""

    @pytest.mark.asyncio
    async def test_ids_beside_typed_text_decide_the_answer(self) -> None:
        saw = await _model_saw([{"questionUuid": "q-1", "optionIds": ["rec-expense"]}], "the travel one")
        assert "Expense policy" in saw and "travel one" not in saw

    @pytest.mark.asyncio
    async def test_the_classic_answer_is_the_durable_runs_request(self) -> None:
        from app.harness.assembly.context import _reply_as_its_ids_say

        answers = [{"questionUuid": "q-1", "optionIds": ["rec-expense"]}]
        durable = _reply_as_its_ids_say("the travel one", answers, _history())
        assert durable == _text("Expense policy")
        assert "Expense policy" in await _model_saw(answers, "the travel one")

    @pytest.mark.asyncio
    async def test_typed_text_stored_as_a_request_of_its_own_keeps_no_ids(self) -> None:
        resumed = await _resumed(
            [{"questionUuid": "q-1", "optionIds": ["rec-expense"]}], "the travel one", open_card_reply=False,
        )
        assert resumed == []


class TestFilesSentWithAReplyReadByItsIds:
    @pytest.mark.asyncio
    async def test_a_typed_reply_read_by_its_ids_keeps_the_files_sent_with_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A resumed run adds no goal message, so the files travel on the answer, read by ids or by text."""
        import app.agents.agent_loop.factory as factory

        async def _files(_context: Any, _logger: Any, **_budget: Any) -> tuple[str, list[Any]]:  # noqa: ANN401
            return "\n\nAttached files from the user:\nlog.txt: connection pool exhausted", []

        monkeypatch.setattr(factory, "resolve_attachments_for_goal", _files)
        context = make_context(
            conversation_id="conv-1", previous_conversations=_history(),
            card_answers=parse_card_answers([{"questionUuid": "q-1", "optionIds": ["rec-expense"]}]),
        )
        context.config_service.get_config = AsyncMock(return_value=None)
        context.tool_state["attachments"] = [{"recordId": "r1"}]
        agent, _runtime, _goal, _ = await PipesHubAgentFactory().create(context, context.llm, "quick", query="the travel one")
        result = json.loads(str((await agent.context.messages())[-1].content))
        assert result["status"] == "answered"
        assert "Expense policy" in result["answers"]
        assert "connection pool exhausted" in result["files"]
        assert 'They attached files with it, in "files".' in result["next"]
