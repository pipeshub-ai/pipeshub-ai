"""A durable run's card reply ids and answer-choice pick (carried in the run's input).

A card reply's option ids (``cardAnswers``) are the client's: the run keeps them only when they check against a card the
saved history showed, resumes by the question's ``uuid`` and option ids, and reads the reply's text for a client that
sent none or whose ids do not check. A pick from a block of answer choices (``answerChoice``) is the server's: the run
answers the block's question again and only read-only tools may run.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.card_reply import (
    card_answer_texts,
    card_replies,
    card_reply_text,
)
from app.harness.assembly.context import RunContext
from app.harness.assembly.grounding_gate import answers_job_question
from app.harness.contracts.state import RunInputSnapshot
from app.harness.grounding import JOB_ASK_INTENT
from app.harness.journal_node.client import _input_text  # pyright: ignore[reportPrivateUsage]
from harness_core.kernel.hooks.events import HookEvent
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w
from .test_parity import _full_grant

if TYPE_CHECKING:
    from collections.abc import Iterator

SAME_WORDS = "Which handbook do you mean?"


def _card(uuid: str, *, intent: str, options: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "tool_name": "internaltools__ask_user_question",
        "status": "success",
        "args": {"user_intent": intent, "questions": [{"question": SAME_WORDS}]},
        "result": {
            "questions": [
                {"uuid": uuid, "question": SAME_WORDS, "options": [{"id": i, "label": label} for i, label in options]}
            ]
        },
    }


# Two cards of one saved turn ask the same words: the job's own question, and one the model asked. Two options of the
# model's card share a label and differ by id (each names another record).
HISTORY: tuple[dict[str, Any], ...] = (
    {"role": "user_query", "content": "summarise the handbook"},
    {
        "role": "bot_response",
        "content": "",
        "tool_results": [
            _card("u-job", intent=JOB_ASK_INTENT, options=[("a1", "Handbook")]),
            _card("u-own", intent="clarify", options=[("o1", "Handbook"), ("o2", "Handbook")]),
        ],
    },
)
TEXT = f'User selections:\n1. "{SAME_WORDS}" → Handbook'


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    with w.deployment():
        yield


def _run(input_extra: dict[str, Any] | None = None, *, query: str = TEXT, previous: Any = HISTORY) -> RunContext:  # noqa: ANN401
    spec = w.pinned_spec(**_full_grant(w.agent_doc()))
    claim = w.claim(spec, query=query, previous=list(previous))
    snapshot = RunInputSnapshot.model_validate({**claim.run.input.model_dump(by_alias=True), **(input_extra or {})})  # type: ignore[union-attr]
    return RunContext.from_claim(dataclasses.replace(claim, run=claim.run.model_copy(update={"input": snapshot})))  # type: ignore[union-attr]


def _ids(uuid: str, *option_ids: str) -> dict[str, Any]:
    return {"cardAnswers": [{"questionUuid": uuid, "optionIds": list(option_ids)}]}


def test_ids_that_check_against_a_saved_card_are_kept_as_sent() -> None:
    run = _run(_ids("u-own", "o2"))
    assert run.card_answers == ({"questionUuid": "u-own", "optionIds": ["o2"]},)


@pytest.mark.parametrize(
    "forged",
    [_ids("u-nothing", "o1"), _ids("u-own", "o9"), _ids("u-own", "a1"), {"cardAnswers": [
        {"questionUuid": "u-own", "optionIds": ["o1"]}, {"questionUuid": "u-forged", "optionIds": ["x"]}]}],
)
def test_ids_that_do_not_check_are_ignored_whole_and_the_text_is_read(forged: dict[str, Any]) -> None:
    run = _run(forged)
    assert run.card_answers == ()
    assert [(r.uuid, r.answer) for r in card_replies(run)] == [(None, "Handbook")]


def test_ids_on_a_run_that_replies_to_no_card_are_ignored() -> None:
    """The same ids that check against the card, on a request of its own (the card was answered and the history has moved on)."""
    moved_on = (*HISTORY, {"role": "user_query", "content": TEXT}, {"role": "bot_response", "content": "Here it is."})
    own_request = _run(_ids("u-own", "o2"), query="Something else entirely", previous=moved_on)
    assert own_request.card_answers == ()
    # Typed straight after the card, or the tapped text while a card was shown, is a card reply.
    assert _run(_ids("u-own", "o2"), query="the second handbook").card_answers != ()
    assert _run(_ids("u-own", "o2"), query=TEXT, previous=moved_on).card_answers != ()


def test_a_reply_without_ids_is_read_from_its_text() -> None:
    run = _run()
    assert run.card_answers == ()
    assert card_reply_text(run) == TEXT
    assert [(r.uuid, r.question, r.answer) for r in card_replies(run)] == [(None, SAME_WORDS, "Handbook")]


def test_the_special_card_ids_check_and_read_as_the_card_sends_them() -> None:
    run = _run(_ids("u-own", "__no_preference__"))
    assert run.card_answers != ()
    assert [(r.uuid, r.answer) for r in card_replies(run)] == [("u-own", "[No preference]")]


def test_two_options_with_the_same_label_are_told_apart_by_id() -> None:
    first, second = _run(_ids("u-own", "o1")), _run(_ids("u-own", "o2"))
    # The label is the same text; the run knows which option was picked.
    assert card_replies(first)[0].answer == card_replies(second)[0].answer == "Handbook"
    assert first.card_answers[0]["optionIds"] == ["o1"] and second.card_answers[0]["optionIds"] == ["o2"]


def test_the_reply_answers_the_question_it_names_not_one_with_the_same_wording() -> None:
    # By wording, a reply to either card looks like an answer to the job's question (the control).
    assert answers_job_question(_run()) is True
    # By uuid, the reply that names the model's own card is not the job's answer, and one that names the job's is.
    assert answers_job_question(_run(_ids("u-own", "o1"))) is False
    assert answers_job_question(_run(_ids("u-job", "a1"))) is True


def test_the_text_for_a_job_comes_from_the_card_the_ids_name() -> None:
    """The reply's text names one option and its checked id another: the job is handed the option the id names."""
    from harness_core.gateway.asking import question_key

    labelled = (
        HISTORY[0],
        {**HISTORY[1], "tool_results": [
            _card("u-own", intent="clarify", options=[("o1", "Old handbook"), ("o2", "New handbook")]),
        ]},
    )
    says_old = f'User selections:\n1. "{SAME_WORDS}" → Old handbook'
    run = _run(_ids("u-own", "o2"), query=says_old, previous=labelled)
    assert card_answer_texts(run) == {question_key(SAME_WORDS): "New handbook"}
    # Control: without ids the text is all there is, and it names the other option.
    assert card_answer_texts(_run(query=says_old, previous=labelled)) == {question_key(SAME_WORDS): "Old handbook"}


def test_a_pick_is_exposed_on_the_run_and_the_run_asks_the_block_s_question() -> None:
    pick = {"blockId": "blk1", "options": [{"id": "o1", "recordId": "r1"}], "question": "What is the travel policy?"}
    run = _run({"answerChoice": pick}, query="Use the other copy", previous=())
    assert run.answer_choice == {"blockId": "blk1", "options": [{"id": "o1", "recordId": "r1"}]}
    # The server's question is what the run is asked, never the client's own text.
    claim_run = w.claim(w.pinned_spec(**_full_grant(w.agent_doc())), query="Use the other copy").run
    assert _input_text(claim_run) == "Use the other copy"  # type: ignore[arg-type]
    picked = claim_run.model_copy(  # type: ignore[union-attr]
        update={"input": RunInputSnapshot.model_validate({**claim_run.input.model_dump(by_alias=True), "answerChoice": pick})}  # type: ignore[union-attr]
    )
    assert _input_text(picked) == "What is the travel policy?"


def test_a_run_that_is_not_a_pick_has_none() -> None:
    assert _run().answer_choice is None


@pytest.mark.parametrize(
    "bad",
    [
        {"blockId": "b", "options": [], "question": "q"},
        {"blockId": "b", "options": [{"id": "o"}], "question": ""},
        {"blockId": "b", "options": [{"id": "o", "title": "x"}], "question": "q"},
        {"blockId": "", "options": [{"id": "o"}], "question": "q"},
    ],
)
def test_a_pick_that_does_not_hold_up_is_refused_by_the_run_input(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _ = _run({"answerChoice": bad})


async def _pre_tool_use(claim: Any) -> list[str]:  # noqa: ANN401
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    runtime = await PipesHubRuntimeAssembler(w.Services(agent=w.agent_doc()), model_factory=w.model_factory(port)).build(claim)
    registry = runtime.shaper._hooks.registry  # type: ignore[union-attr]
    return [mw.__qualname__ for _, mw in registry.on(HookEvent.PRE_TOOL_USE)._stack]


async def test_only_a_run_that_is_a_pick_has_the_read_only_guard() -> None:
    spec = w.pinned_spec(**_full_grant(w.agent_doc()))
    plain = await _pre_tool_use(w.claim(spec, query="q"))
    base = w.claim(spec, query="q")
    pick = {"blockId": "blk1", "options": [{"id": "o1"}], "question": "q"}
    snapshot = RunInputSnapshot.model_validate({**base.run.input.model_dump(by_alias=True), "answerChoice": pick})  # type: ignore[union-attr]
    picked = await _pre_tool_use(dataclasses.replace(base, run=base.run.model_copy(update={"input": snapshot})))  # type: ignore[union-attr]
    assert not any("answer_choice_guard" in n for n in plain)
    assert any("answer_choice_guard" in n for n in picked)
    assert [n for n in picked if "answer_choice_guard" not in n] == plain


POLICY_HISTORY: tuple[dict[str, Any], ...] = (
    {"role": "user_query", "content": "which policy applies to travel?"},
    {
        "role": "bot_response",
        "content": "",
        "tool_results": [{
            "tool_name": "internaltools__ask_user_question",
            "status": "success",
            "result": {"questions": [{"uuid": "u-policy", "question": "Which policy do you mean?", "options": [
                {"id": "opt-travel", "label": "Travel policy"}, {"id": "opt-expense", "label": "Expense policy"},
            ]}]},
        }],
    },
)
POLICY_TEXT = 'User selections:\n1. "Which policy do you mean?" → Travel policy'


def test_the_run_reads_a_reply_as_its_ids_say_when_the_text_names_another_option() -> None:
    """The run's own request (what the model is given, what its goal and searches read) is the reply rebuilt from the
    saved card's labels for the checked ids, not the client's text."""
    run = _run(_ids("u-policy", "opt-expense"), query=POLICY_TEXT, previous=POLICY_HISTORY)
    assert run.query == 'User selections:\n1. "Which policy do you mean?" → Expense policy'
    assert card_reply_text(run) == run.query


def test_a_reply_whose_ids_do_not_check_keeps_its_text() -> None:
    assert _run(_ids("u-policy", "opt-made-up"), query=POLICY_TEXT, previous=POLICY_HISTORY).query == POLICY_TEXT
    assert _run(query=POLICY_TEXT, previous=POLICY_HISTORY).query == POLICY_TEXT


def _admitted(at_ms: int, query: str, input_extra: dict[str, Any] | None = None) -> RunContext:
    expiring = (HISTORY[0], {**HISTORY[1], "tool_results": [
        {**row, "result": {**row["result"], "expiresAt": "2026-01-02T00:00:00.000Z"}} for row in HISTORY[1]["tool_results"]
    ]})
    spec = w.pinned_spec(**_full_grant(w.agent_doc()))
    claim = w.claim(spec, query=query, previous=list(expiring))
    snapshot = RunInputSnapshot.model_validate({**claim.run.input.model_dump(by_alias=True), **(input_extra or {})})  # type: ignore[union-attr]
    return RunContext.from_claim(dataclasses.replace(claim, run=claim.run.model_copy(  # type: ignore[union-attr]
        update={"created_at": at_ms, "input": snapshot})))


def test_text_typed_after_a_card_is_read_as_of_the_runs_admission_not_its_claim() -> None:
    """Node decided the message when it admitted the run (and keeps that decision in the history); the run decides it
    the same way however long it waited for a worker, so the run and every later read agree."""
    before, after = 1767225600000, 1767398400000  # 2026-01-01, 2026-01-03 (the card expires 2026-01-02)
    assert _admitted(before, "the second handbook").open_card_reply is True
    assert _admitted(after, "the second handbook").open_card_reply is False
    # A tapped reply is not text typed at the card.
    assert _admitted(before, TEXT).open_card_reply is False


def test_ids_beside_text_typed_after_the_card_expired_do_not_turn_it_into_a_reply() -> None:
    """Typed after the card expired, the text is a request of its own: ids sent beside it are not a card reply's, so
    they neither rewrite the request nor reach the run. While the card is open the same message answers it by its ids;
    a tapped reply answers it by its ids either way."""
    before, after = 1767225600000, 1767398400000  # 2026-01-01, 2026-01-03 (the card expires 2026-01-02)
    expired = _admitted(after, "the second handbook", _ids("u-own", "o2"))
    assert expired.open_card_reply is False
    assert expired.card_answers == ()
    assert expired.query == "the second handbook"
    still_open = _admitted(before, "the second handbook", _ids("u-own", "o2"))
    assert still_open.card_answers == ({"questionUuid": "u-own", "optionIds": ["o2"]},)
    assert still_open.query != "the second handbook"
    tapped = _admitted(after, TEXT, _ids("u-own", "o2"))
    assert tapped.card_answers == ({"questionUuid": "u-own", "optionIds": ["o2"]},)


def test_a_reply_to_a_card_of_records_is_read_as_the_server_checked_it() -> None:
    """A durable run's history never holds a card's record options (it holds only that a card was shown), so the reply's
    ids cannot be checked again here and are not kept. The run reads the request the server wrote from the ids it
    checked against the stored card: the question and the option's place, never a record's id or words."""
    from app.agents.agent_loop.pre_run_questions import RECORD_CHOICE_QUESTION

    as_run_history = (
        {"role": "user_query", "content": "find the plan"},
        {"role": "bot_response", "content": "", "tool_results": [{
            "tool_name": "internaltools__ask_user_question", "status": "success",
            "result": {"withheld": "A question card was shown."},
        }]},
    )
    checked_by_server = f'User selections:\n1. "{RECORD_CHOICE_QUESTION}" → Option 2'
    run = _run(_ids("q-records", "rec-b"), query=checked_by_server, previous=as_run_history)
    assert run.card_answers == ()
    assert run.query == card_reply_text(run) == checked_by_server
    assert [(r.question, r.answer) for r in card_replies(run)] == [(RECORD_CHOICE_QUESTION, "Option 2")]
    assert "rec-b" not in run.query
