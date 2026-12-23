"""A run answers, takes a message the person added, and ends before a model answered that one: the first answer, which
the person has read and gone on from, keeps its text, and what the run ends with is a part of its own after it."""

from __future__ import annotations

from typing import Any

import pytest

from app.harness.presentation import PipesHubPresenter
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


async def _part_texts(ending: RunEnding) -> list[str]:
    context = make_context(conversation_id="s-1", protocol="agui", run_id="run-1")
    events = await PipesHubPresenter(context, ToolRegistry()).finalize(ending)
    [event] = [e for e in events if e.type == "x.pipeshub.answer.finalized"]
    return list(event.data["partTexts"])  # type: ignore[arg-type]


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
