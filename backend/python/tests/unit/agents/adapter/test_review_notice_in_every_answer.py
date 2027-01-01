"""A strict request whose review failed says so in the answer it delivers, whichever text that is: the empty-answer
fallback, or the prose a cut-short durable run's settled outcome puts in place of the finalized answer."""

from __future__ import annotations

from typing import Any, cast

import pytest

from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from app.harness.presentation import PipesHubPresenter
from app.modules.retrieval.retrieved_review import (
    DEFAULT_REVIEW_NOTICE,
    REVIEW_NOTICE_DUE_STATE_KEY,
)
from harness_core.engines.outcome.deliverable import ANSWER
from harness_core.engines.outcome.ledger import OutcomeLedger
from harness_core.engines.outcome.loop import loop_settled
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.core.turn_limit import cut_short_fallback
from harness_core.kernel.durable.ports import RunEnding
from harness_core.tools.registry import ToolRegistry
from tests.unit.agents.adapter.conftest import make_context

pytestmark = pytest.mark.asyncio

RUN = "run-1"


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def write(self, event: dict) -> bool:
        self.events.append(event)
        return True


@pytest.mark.parametrize("output", ["", None, "   "])
async def test_the_empty_answer_fallback_carries_the_notice(output: str | None) -> None:
    context = make_context()
    context.tool_state[REVIEW_NOTICE_DUE_STATE_KEY] = True
    sink = _Sink()
    result = await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=True, agent_error=None, agent_output=output, event_sink=sink,
    )
    assert result["answerMatchType"] == "Fallback Response"
    assert result["answer"].endswith(DEFAULT_REVIEW_NOTICE)
    assert context.tool_state["response"].endswith(DEFAULT_REVIEW_NOTICE)
    assert any(DEFAULT_REVIEW_NOTICE in str(e["data"].get("accumulated", "")) for e in sink.events if e.get("data"))


async def test_the_empty_answer_fallback_has_no_notice_when_none_is_due() -> None:
    context = make_context()
    result = await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=True, agent_error=None, agent_output="", event_sink=_Sink(),
    )
    assert DEFAULT_REVIEW_NOTICE not in result["answer"]


def _finalized(events: list[Any]) -> dict[str, Any]:
    [data] = [cast("dict[str, Any]", e.data) for e in events if e.type == "x.pipeshub.answer.finalized"]
    return data


@pytest.mark.parametrize("written", [False, True])
async def test_the_settled_prose_of_a_cut_short_run_carries_the_notice(written: bool) -> None:
    presenter = PipesHubPresenter(make_context(conversation_id="s-1", protocol="agui", run_id=RUN), ToolRegistry())
    presenter.use_outcome(list, settle=lambda ending: loop_settled(ending, RUN, OutcomeLedger(), ANSWER))
    presenter._context.tool_state[REVIEW_NOTICE_DUE_STATE_KEY] = True
    answer = "Partial findings." if written else cut_short_fallback("time", ["web_search"])
    events = await presenter.finalize(RunEnding(
        outcome="answered", texts=(answer,), answer=answer, truncated_by="time",
        tool_calls=(ToolCall(id="c1", name="web_search", arguments={}),),
    ))
    data = _finalized(events)
    assert data["answer"].endswith(DEFAULT_REVIEW_NOTICE)
    assert data["answer"].count(DEFAULT_REVIEW_NOTICE) == 1
    assert any(text.endswith(DEFAULT_REVIEW_NOTICE) for text in data["partTexts"])
