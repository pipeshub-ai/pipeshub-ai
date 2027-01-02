"""A card reply's option ids (the request's ``answers``): checked against the saved card, then used to find the card
by its questions' ids rather than their wording."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.agent_loop_lib.context.manager import ContextManager
from app.agent_loop_lib.core.messages import ToolMessage
from app.agents.agent_loop.card_answers import (
    NO_PREFERENCE_ID,
    SOMETHING_ELSE_ID,
    CardAnswer,
    answers_a_card,
    card_choices,
    checked_card_answers,
    parse_card_answers,
)
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.factory import (
    _convert_conversation_turn,
    card_already_answered,
    inject_ask_user_question_resume,
    last_real_user_query,
    request_card_answers,
)
from app.modules.agents.chat_extension import ChatExtension

QUESTION = "Which report?"
REPLY = f'User selections:\n1. "{QUESTION}" → Q3 report'


def _card(call_id: str, uuid: str, options: list[tuple[str, str]]) -> dict:
    payload = {
        "name": "ask_user_question",
        "questions": [
            {"uuid": uuid, "question": QUESTION, "options": [{"id": i, "label": label} for i, label in options], "multiSelect": False},
        ],
    }
    return {"tool_id": call_id, "tool_name": "internaltools__ask_user_question", "result": json.dumps(payload), "status": "success"}


SAME_LABELS = [("rec-a", "Q3 report"), ("rec-b", "Q3 report")]


def _history() -> list[dict]:
    """Two requests, each with a card asking the same words; the first card was answered."""
    return [
        {"role": "user_query", "content": "Find last year's report"},
        {"role": "bot_response", "content": "", "tool_results": [_card("ask_one", "q-old", SAME_LABELS)]},
        {"role": "user_query", "content": REPLY, "answers": [{"questionUuid": "q-old", "optionIds": ["rec-a"]}]},
        {"role": "bot_response", "content": "Here is last year's."},
        {"role": "user_query", "content": "Find this year's report"},
        {"role": "bot_response", "content": "", "tool_results": [_card("ask_two", "q-new", SAME_LABELS)]},
    ]


class TestParse:
    def test_well_formed_answers(self) -> None:
        assert parse_card_answers([{"questionUuid": "q", "optionIds": ["a"], "text": "x"}]) == (CardAnswer("q", ("a",), "x"),)

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            [],
            "User selections: 1",
            [{"optionIds": ["a"]}],
            [{"questionUuid": "", "optionIds": []}],
            [{"questionUuid": "q", "optionIds": [""]}],
            [{"questionUuid": "q", "optionIds": "a"}],
            [{"questionUuid": "q", "optionIds": [f"o{i}" for i in range(9)]}],
            [{"questionUuid": "q" * 65, "optionIds": []}],
            [{"questionUuid": "q", "optionIds": [], "text": 3}],
            [{"questionUuid": f"q{i}", "optionIds": []} for i in range(13)],
            [{"questionUuid": "q", "optionIds": []}, {"questionUuid": "q", "optionIds": []}],
            [{"questionUuid": "q", "optionIds": []}, "junk"],
        ],
    )
    def test_any_malformed_item_drops_them_all(self, raw: object) -> None:
        assert parse_card_answers(raw) == ()


class TestChecked:
    def test_ids_of_the_card_check(self) -> None:
        sent = parse_card_answers([{"questionUuid": "q-new", "optionIds": ["rec-b"]}])
        assert checked_card_answers(_history(), sent) == sent

    @pytest.mark.parametrize("special", [SOMETHING_ELSE_ID, NO_PREFERENCE_ID])
    def test_the_cards_own_choices_check(self, special: str) -> None:
        sent = parse_card_answers([{"questionUuid": "q-new", "optionIds": [special], "text": "neither"}])
        assert checked_card_answers(_history(), sent) == sent

    @pytest.mark.parametrize(
        "raw",
        [
            [{"questionUuid": "q-forged", "optionIds": ["rec-a"]}],
            [{"questionUuid": "q-new", "optionIds": ["rec-forged"]}],
            [{"questionUuid": "q-new", "optionIds": ["rec-b"]}, {"questionUuid": "q-forged", "optionIds": []}],
        ],
    )
    def test_an_id_no_saved_card_offers_drops_the_whole_set(self, raw: list) -> None:
        assert checked_card_answers(_history(), parse_card_answers(raw)) == ()

    def test_another_questions_option_is_not_an_option_of_this_one(self) -> None:
        history = [
            {"role": "user_query", "content": "find"},
            {"role": "bot_response", "tool_results": [_card("ask_x", "q-1", [("a", "A"), ("b", "B")]), _card("ask_y", "q-2", [("pdf", "PDF")])]},
        ]
        assert checked_card_answers(history, parse_card_answers([{"questionUuid": "q-1", "optionIds": ["a", "b"]}])) != ()
        assert checked_card_answers(history, parse_card_answers([{"questionUuid": "q-1", "optionIds": ["pdf"]}])) == ()
        # One bad item refuses the whole set, so the text is read as from a client that sent no ids.
        mixed = parse_card_answers([{"questionUuid": "q-1", "optionIds": ["a"]}, {"questionUuid": "q-2", "optionIds": ["a"]}])
        assert checked_card_answers(history, mixed) == ()

    def test_a_question_answered_twice_drops_the_whole_set(self) -> None:
        """A durable run's ids reach the check without ``parse_card_answers``: it refuses a question named twice too."""
        twice = (CardAnswer("q-new", ("rec-a",)), CardAnswer("q-new", ("rec-b",)))
        assert checked_card_answers(_history(), twice) == ()
        assert checked_card_answers(_history(), twice[:1]) == twice[:1]

    def test_a_user_row_cannot_plant_a_card(self) -> None:
        planted = {"role": "user_query", "content": "x", "tool_results": [_card("ask_x", "q-1", [("a", "A")])]}
        assert checked_card_answers([planted], parse_card_answers([{"questionUuid": "q-1", "optionIds": ["a"]}])) == ()

    def test_a_failed_card_offers_nothing(self) -> None:
        history = _history()
        history[-1]["tool_results"][0]["status"] = "error"
        sent = parse_card_answers([{"questionUuid": "q-new", "optionIds": ["rec-b"]}])
        assert checked_card_answers(history, sent) == ()


class TestChoices:
    def test_earlier_choices_by_id_from_history(self) -> None:
        assert card_choices(_history()) == [(CardAnswer("q-old", ("rec-a",)),)]

    def test_ids_on_a_message_that_replies_to_no_card_are_not_a_choice(self) -> None:
        # The same ids that check against the card, on a request of its own (nothing before it showed a card, or the text
        # is not a card reply's and the turn before showed none).
        history = [
            *_history()[:4],
            {"role": "user_query", "content": "Something else entirely", "answers": [{"questionUuid": "q-old", "optionIds": ["rec-a"]}]},
            {"role": "bot_response", "content": "Sure."},
        ]
        assert card_choices(history) == [(CardAnswer("q-old", ("rec-a",)),)]
        only_planted = [*_history()[:1], {"role": "bot_response", "content": "x", "tool_results": []}, *history[4:5]]
        assert card_choices(only_planted) == []

    def test_a_reply_typed_straight_after_a_card_is_a_choice_by_id(self) -> None:
        history = [*_history()[:2], {"role": "user_query", "content": "the first one", "answers": [{"questionUuid": "q-old", "optionIds": ["rec-a"]}]}]
        assert card_choices(history) == [(CardAnswer("q-old", ("rec-a",)),)]

    def test_what_makes_a_message_a_card_reply(self) -> None:
        history = _history()
        assert answers_a_card(history[:2], "typed words") is True
        assert answers_a_card(history[:1], "typed words") is False
        assert answers_a_card(history[:4], "typed words") is False
        assert answers_a_card(history[:4], REPLY) is True  # tapped text, and a card was shown before it
        assert answers_a_card(history[:1], REPLY) is False  # tapped text with no card before it
        assert answers_a_card(None, REPLY) is False
        assert answers_a_card(history[:2], None) is True

    def test_forged_or_early_ids_in_history_are_left_out(self) -> None:
        history = [
            {"role": "user_query", "content": REPLY, "answers": [{"questionUuid": "q-old", "optionIds": ["rec-a"]}]},
            *_history()[1:2],
            {"role": "user_query", "content": REPLY, "answers": [{"questionUuid": "q-old", "optionIds": ["rec-forged"]}]},
            {"role": "user_query", "content": REPLY},
        ]
        assert card_choices(history) == []


class TestMatchedByQuestionId:
    def test_a_second_tab_answering_the_older_card_is_told_it_was_answered(self) -> None:
        ids = {"q-old"}
        assert card_already_answered(_history(), REPLY, question_uuids=ids) is True
        # By wording alone the reply matches the newer, open card, and would be run against it.
        assert card_already_answered(_history(), REPLY) is False

    def test_an_answer_to_the_open_card_by_id_runs(self) -> None:
        assert card_already_answered(_history(), REPLY, question_uuids={"q-new"}) is False

    def test_a_reply_to_an_earlier_card_with_the_same_words_does_not_answer_a_later_one(self) -> None:
        # Card q-a is answered; card q-b asks the same words; a second tab then answers q-a again by id.
        history = [
            {"role": "user_query", "content": "file a bug"},
            {"role": "bot_response", "content": "", "tool_results": [_card("ask_a", "q-a", SAME_LABELS)]},
            {"role": "user_query", "content": REPLY, "answers": [{"questionUuid": "q-a", "optionIds": ["rec-a"]}]},
            {"role": "bot_response", "content": "", "tool_results": [_card("ask_b", "q-b", SAME_LABELS)]},
            {"role": "user_query", "content": REPLY, "answers": [{"questionUuid": "q-a", "optionIds": ["rec-b"]}]},
            {"role": "bot_response", "content": "Already answered."},
        ]
        assert card_already_answered(history, REPLY, question_uuids={"q-b"}) is False

    def test_the_chat_extension_finds_the_card_by_the_checked_ids(self) -> None:
        def context(answers: tuple) -> SimpleNamespace:
            return SimpleNamespace(previous_conversations=_history(), card_answers=answers, conversation_id="c-1", run_id="r-1")

        assert ChatExtension().resolve_resume(REPLY, context((CardAnswer("q-old", ("rec-a",)),))) == (REPLY, "Find last year's report")
        # Without ids the wording finds the newer card.
        assert ChatExtension().resolve_resume(REPLY, context(()))[1] == "Find this year's report"

    def test_the_goal_is_the_request_that_asked_the_card_named_by_id(self) -> None:
        assert last_real_user_query(_history(), "x", answers=REPLY, question_uuids={"q-old"}) == "Find last year's report"
        assert last_real_user_query(_history(), "x", answers=REPLY, question_uuids={"q-new"}) == "Find this year's report"
        assert last_real_user_query(_history(), "x", answers=REPLY) == "Find this year's report"

    @pytest.mark.asyncio
    async def test_the_resume_answers_the_call_whose_card_has_that_question_id(self) -> None:
        turns = [
            {"role": "user_query", "content": "Find a report"},
            {"role": "bot_response", "content": "", "tool_results": [_card("ask_one", "q-old", SAME_LABELS), _card("ask_two", "q-new", SAME_LABELS)]},
        ]
        for uuids, expected in (({"q-old"}, "ask_one"), ({"q-new"}, "ask_two"), (None, "ask_two")):
            ctx = ContextManager()
            for turn in turns:
                for message in _convert_conversation_turn(turn):
                    await ctx.add(message)
            await inject_ask_user_question_resume(SimpleNamespace(context=ctx), REPLY, question_uuids=uuids)
            answered = [m for m in await ctx.messages() if isinstance(m, ToolMessage) and "answered" in str(m.content)]
            assert [m.tool_call_id for m in answered] == [expected]

    @pytest.mark.asyncio
    async def test_a_reply_naming_a_card_the_history_does_not_hold_answers_no_other_card(self) -> None:
        # The card the reply names is not in this history (its turn was cut, or its card withheld); a later card is.
        turns = [
            {"role": "user_query", "content": "Find a report"},
            {"role": "bot_response", "content": "", "tool_results": [_card("ask_two", "q-new", SAME_LABELS)]},
        ]
        ctx = ContextManager()
        for turn in turns:
            for message in _convert_conversation_turn(turn):
                await ctx.add(message)
        await inject_ask_user_question_resume(SimpleNamespace(context=ctx), REPLY, question_uuids={"q-gone"})
        answered = [m for m in await ctx.messages() if isinstance(m, ToolMessage) and "answered" in str(m.content)]
        assert [m.tool_call_id for m in answered] == ["ask_user_question_resume"]


class TestRequest:
    def _context(self, sent: list | None) -> SimpleNamespace:
        return SimpleNamespace(card_answers=parse_card_answers(sent), previous_conversations=_history())

    def test_checked_ids_of_a_tapped_reply_are_kept(self) -> None:
        kept = request_card_answers(self._context([{"questionUuid": "q-new", "optionIds": ["rec-b"]}]), tapped=True)
        assert kept == (CardAnswer("q-new", ("rec-b",)),)

    def test_typed_replies_and_unchecked_ids_keep_none(self) -> None:
        assert request_card_answers(self._context([{"questionUuid": "q-new", "optionIds": ["rec-b"]}]), tapped=False) == ()
        assert request_card_answers(self._context([{"questionUuid": "q-new", "optionIds": ["rec-x"]}]), tapped=True) == ()
        assert request_card_answers(self._context(None), tapped=True) == ()

    def test_the_request_field_reaches_the_agent_context(self) -> None:
        from app.agents.agent_loop.context import _card_answers

        assert _card_answers([{"questionUuid": "q", "optionIds": ["a"]}]) == (CardAnswer("q", ("a",)),)
        assert _card_answers("junk") == ()
        assert AgentContext.model_fields["card_answers"].default == ()

    def test_both_chat_routes_take_the_field(self) -> None:
        from app.api.routes.agent import ChatQuery as AgentChatQuery
        from app.api.routes.chatbot import ChatQuery

        for model in (ChatQuery, AgentChatQuery):
            assert model(query=REPLY, answers=[{"questionUuid": "q", "optionIds": ["a"]}]).answers == [
                {"questionUuid": "q", "optionIds": ["a"]},
            ]
            assert model(query="hi").answers is None


# The history the chat service sends for a card turn as it is stored: the question row holds the saved card, and the
# answer's own transcript holds the ask call. The ask call's result carries that saved card (with its expiry), not
# the call's one-line summary, so every rule below can find the card by its question ids.
_SAVED_CARD = {
    "name": "ask_user_question",
    "questions": [{"uuid": "uuid-4", "question": "Which region should the report cover?", "multiSelect": False,
                   "options": [{"id": "opt_europe", "label": "Europe", "isUserInput": False},
                               {"id": "opt_asia", "label": "Asia Pacific", "isUserInput": False}]}],
    "expiresAt": "2026-01-02T00:00:00.000Z",
}
_SENT_HISTORY = [
    {"role": "user_query", "content": "Make the report"},
    {"role": "bot_response", "content": "", "tool_results": [{
        "tool_id": "call-ask", "tool_name": "internaltools__ask_user_question",
        "args": {"questions": [{"question": "Which region should the report cover?", "options": [{"label": "Europe"}]}]},
        "result": json.dumps(_SAVED_CARD), "result_summary": "Completed successfully", "status": "success",
    }]},
]
_EUROPE = 'User selections:\n1. "Which region should the report cover?" → Europe'


class TestTheHistoryAsSent:
    def test_reply_ids_check_against_it(self) -> None:
        answers = (CardAnswer("uuid-4", ("opt_asia",)),)
        assert checked_card_answers(_SENT_HISTORY, answers) == answers

    def test_the_cards_labels_are_known_for_the_resume_text(self) -> None:
        from app.agents.agent_loop.card_answers import card_question_details

        assert card_question_details(_SENT_HISTORY)["uuid-4"][1]["opt_asia"] == "Asia Pacific"

    def test_earlier_choices_are_found(self) -> None:
        reply = {"role": "user_query", "content": _EUROPE, "answers": [{"questionUuid": "uuid-4", "optionIds": ["opt_europe"]}]}
        assert card_choices([*_SENT_HISTORY, reply, {"role": "bot_response", "content": "ok"}]) == [
            (CardAnswer("uuid-4", ("opt_europe",)),),
        ]

    def test_a_typed_reply_after_the_cards_expiry_is_a_request_of_its_own(self) -> None:
        from datetime import datetime, timezone

        from app.agents.agent_loop.factory import is_open_card_reply

        assert is_open_card_reply(_SENT_HISTORY, "Europe", now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        assert not is_open_card_reply(_SENT_HISTORY, "Europe", now=datetime(2026, 1, 3, tzinfo=timezone.utc))

    def test_a_request_typed_after_the_card_expired_stays_a_request_when_read_later(self) -> None:
        """Card A expired, the person typed a new request (stored as one), that request asked card B, and the person
        answered B: the answer resumes the new request, whatever the clock says when the history is read."""
        from app.agents.agent_loop.resume import (
            last_real_user_query,
            resolve_card_resume,
        )

        card_b = {**_SAVED_CARD, "questions": [{**_SAVED_CARD["questions"][0], "uuid": "uuid-5",
                                                "question": "Which quarter?"}]}
        history = [
            *_SENT_HISTORY,
            {"role": "user_query", "content": "Summarise the travel policy", "openCardReply": False},
            {"role": "bot_response", "content": "", "tool_results": [{**_SENT_HISTORY[1]["tool_results"][0],
                                                                       "result": json.dumps(card_b)}]},
        ]
        reply = 'User selections:\n1. "Which quarter?" → Europe'
        _, goal = resolve_card_resume(reply, history, question_uuids={"uuid-5"})
        assert goal == "Summarise the travel policy"
        assert last_real_user_query(history, "") == "Summarise the travel policy"

    def test_a_typed_reply_stored_as_the_cards_answer_stays_one_after_the_card_expires(self) -> None:
        from app.agents.agent_loop.factory import last_real_user_query

        history = [*_SENT_HISTORY, {"role": "user_query", "content": "Europe", "openCardReply": True},
                   {"role": "bot_response", "content": "Here is the report"}]
        assert last_real_user_query(history, "") == "Make the report"

    def test_the_decision_stored_with_the_message_wins_over_the_clock(self) -> None:
        from datetime import datetime, timezone

        from app.agents.agent_loop.factory import is_open_card_reply

        before, after = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 3, tzinfo=timezone.utc)
        assert is_open_card_reply(_SENT_HISTORY, "Europe", now=after, open_card_reply=True)
        assert not is_open_card_reply(_SENT_HISTORY, "Europe", now=before, open_card_reply=False)
        # Not decided (an older server): the clock decides, as before.
        assert is_open_card_reply(_SENT_HISTORY, "Europe", now=before, open_card_reply=None)

    def test_it_is_already_answered_by_question_id(self) -> None:
        reply = {"role": "user_query", "content": _EUROPE}
        history = [*_SENT_HISTORY, reply, {"role": "bot_response", "content": "done"}]
        assert card_already_answered(history, 'User selections:\n1. "Other words" → Europe', question_uuids={"uuid-4"})

    def test_a_request_typed_after_the_card_expired_does_not_answer_it(self) -> None:
        """The message after the card was stored as a request of its own: the card is still unanswered, so a tap on
        it runs."""
        stored_as_request = {"role": "user_query", "content": "Summarise the travel policy", "openCardReply": False}
        history = [*_SENT_HISTORY, stored_as_request, {"role": "bot_response", "content": "Here is the summary"}]
        assert not card_already_answered(history, _EUROPE, question_uuids={"uuid-4"})
        assert not card_already_answered(history, _EUROPE)
        # Stored as the card's reply (or before that was decided): the card was answered.
        for decided in ({"openCardReply": True}, {}):
            typed = {"role": "user_query", "content": "Europe", **decided}
            answered = [*_SENT_HISTORY, typed, {"role": "bot_response", "content": "Here is the report"}]
            assert card_already_answered(answered, _EUROPE, question_uuids={"uuid-4"})

    def test_negative_control_a_summary_in_place_of_the_card_finds_nothing(self) -> None:
        summary_only = [_SENT_HISTORY[0], {**_SENT_HISTORY[1], "tool_results": [
            {**_SENT_HISTORY[1]["tool_results"][0], "result": "Completed successfully"},
        ]}]
        assert checked_card_answers(summary_only, (CardAnswer("uuid-4", ("opt_asia",)),)) == ()
