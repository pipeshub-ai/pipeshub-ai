"""A run answers, takes a message the person added, and ends before a model answered that one: the first answer, which
the person has read and gone on from, keeps its text, and what the run ends with is a part of its own after it."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY, turn_profile
from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from app.agents.chat_modes.private_mode import ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from app.harness.presentation import PipesHubPresenter, _DiscardSink
from app.utils.conversation_tasks import register_task
from harness_core.journal.types import JournalEvent, NewEvent
from harness_core.kernel.core.turn_limit import cut_short_fallback
from harness_core.kernel.durable.ports import RunEnding
from harness_core.tools.registry import ToolRegistry
from tests.unit.agents.adapter.conftest import make_context
from tests.unit.harness_core.durable.support import reply, scripted
from tests.unit.harness_core.durable.test_budgetend import (
    FakeWrapUp,
    Ledgered,
    _lookup_world,
    _queue_on_call,
)

ESSAY = "An essay about rivers."
PAGE = "https://example.com/rivers"
CITED = f"Rivers are long, says [a report]({PAGE})."
RAN_OUT = cut_short_fallback("budget", ["web__search"])


def _events(*types: str) -> tuple[JournalEvent, ...]:
    return tuple(
        JournalEvent(
            org_id="org-1",
            session_id="s-1",
            stream_id="s-1",
            run_id="run-1",
            seq=seq,
            type=kind,
            critical=False,
            ts="2026-12-23T12:00:00.000Z",
            writer="worker",
            data={},
        )
        for seq, kind in enumerate(types, start=1)
    )


ANSWERED_THEN_TAKEN = _events("model.response", "x.pipeshub.message.presented", "input.consumed")


async def _finalized(ending: RunEnding) -> dict[str, Any]:
    context = make_context(conversation_id="s-1", protocol="agui", run_id="run-1")
    context.tool_state["web_records"] = [{"url": PAGE, "title": "Rivers", "content": "Rivers are long."}]
    events = await PipesHubPresenter(context, ToolRegistry()).finalize(ending)
    [event] = [e for e in events if e.type == "x.pipeshub.answer.finalized"]
    return dict(event.data)


async def _part_texts(ending: RunEnding) -> list[str]:
    return list((await _finalized(ending))["partTexts"])


@pytest.mark.parametrize("reason", ["budget", "time", "turns"])
async def test_what_a_run_out_of_its_limit_says_comes_after_the_answer(reason: Any) -> None:  # noqa: ANN401
    ending = RunEnding(
        outcome="answered", texts=(ESSAY,), events=ANSWERED_THEN_TAKEN, answer=RAN_OUT, truncated_by=reason
    )
    [first, last] = await _part_texts(ending)
    assert first == ESSAY
    assert last != ESSAY


async def test_an_answer_given_again_as_the_last_one_is_not_written_twice() -> None:
    ending = RunEnding(
        outcome="answered", texts=(ESSAY,), events=ANSWERED_THEN_TAKEN, answer=ESSAY, truncated_by="turns"
    )
    assert await _part_texts(ending) == [ESSAY]


async def test_a_text_no_message_followed_is_replaced_as_before() -> None:
    ending = RunEnding(
        outcome="answered",
        texts=("Let me look that up.",),
        events=_events("input.consumed", "model.response", "x.pipeshub.message.presented"),
        answer=RAN_OUT,
        truncated_by="budget",
    )
    assert len(await _part_texts(ending)) == 1


class _Ending:
    """Keeps how the run ended; journals nothing of its own."""

    ending: RunEnding

    def pre_run(self, _slots: object) -> list[NewEvent]:
        return []

    def response(self, _message: object) -> list[NewEvent]:
        return []

    async def finalize(self, ending: RunEnding) -> list[NewEvent]:
        self.ending = ending
        return []


async def test_the_run_itself_refused_every_call_for_the_added_message_keeps_the_answer() -> None:
    world = _lookup_world()
    world.admit(text="write an essay", max_turns=12)
    _, port = scripted(reply(ESSAY), reply("never"))
    _queue_on_call(port, world, 1, "and 2 + 100?")
    wrap = FakeWrapUp(can_hold=False)
    seen = _Ending()
    kernel = world.kernel(Ledgered(port, wrap, allow=1), wrap_up=wrap, presenter=seen)  # type: ignore[arg-type]
    assert (await world.run(kernel)).status == "completed"
    [first, last] = await _part_texts(seen.ending)
    assert first == ESSAY and last.startswith("This reply stopped early")


def _answered_twice(last: str, outcome: Any = "answered") -> RunEnding:  # noqa: ANN401
    return RunEnding(
        outcome=outcome,
        texts=(CITED, last),
        events=(*ANSWERED_THEN_TAKEN, *_events("model.response", "x.pipeshub.message.presented")),
    )


@pytest.mark.parametrize("last", ["", "---\nConfidence: High"], ids=["empty", "empty once its confidence is read"])
async def test_an_empty_last_answer_keeps_what_the_answer_before_it_cites(last: str) -> None:
    data = await _finalized(_answered_twice(last))
    assert data["answerMatchType"] == "Fallback Response"
    [first, final] = data["partTexts"]
    assert "[1]" in first and final == data["answer"]
    assert len(data["citations"]) == 1


async def test_a_question_to_the_person_keeps_what_the_answer_before_it_cites() -> None:
    context = make_context(conversation_id="s-1", protocol="agui", run_id="run-1")
    context.tool_state["web_records"] = [{"url": PAGE, "title": "Rivers", "content": "Rivers are long."}]
    presenter = PipesHubPresenter(context, ToolRegistry(), report_confidence=True)
    events = await presenter.finalize(_answered_twice("", "needs_input"))
    [event] = [e for e in events if e.type == "x.pipeshub.answer.finalized"]
    assert event.data["answer"] == ""
    assert len(event.data["citations"]) == 1  # type: ignore[arg-type]


async def test_a_question_in_private_mode_keeps_the_card_of_the_file_the_run_made() -> None:
    async def made() -> dict[str, Any]:
        return {"type": "artifacts", "artifacts": [{"fileName": "a.pdf", "mimeType": "application/pdf", "recordId": "r1"}]}

    context = make_context(conversation_id="s-card", protocol="agui", run_id="run-1")
    context.tool_state["web_records"] = [{"url": PAGE, "title": "Rivers", "content": "Rivers are long."}]
    contract = load_contract()
    context.tool_state[PROFILE_STATE_KEY] = ChatProfile(
        ResolvedMode("cpu", contract.policy("cpu"), "stored", False, None, contract.version, {}), STARTING_BUDGETS["cpu"]
    )
    assert turn_profile(context).private
    context.transcript_collector = TranscriptCollector()
    context.transcript_collector.parts = [{"type": "text", "content": CITED}, {"type": "text", "content": ""}]
    register_task("s-card", asyncio.ensure_future(made()))
    completion = await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=True, agent_error=None, event_sink=_DiscardSink(), agent_output="", agent_needs_input="Waiting"
    )
    assert "::artifact[a.pdf](record:r1)" in completion["answer"]
    assert completion["parts"][-1]["content"] == completion["answer"]


async def test_an_empty_answer_alone_cites_nothing() -> None:
    data = await _finalized(RunEnding(outcome="answered", texts=("",), events=ANSWERED_THEN_TAKEN[:2]))
    assert data["citations"] == []
