"""Pre-run clarification: when `intent.parse_intent_and_route()` decides a
request is too ambiguous to safely reorganize into a `Goal`
(`IntentRouteDecision.clarifying_questions` non-empty), `stream_bridge.py`
skips `Agent.run()`/`RespondPipeline` entirely and calls
`emit_pre_run_clarification()` instead — ending the turn in one round-trip,
the same way the legacy LangGraph path's `respond_clarify` branch does
(`app/modules/agents/qna/nodes.py`, `reflection_decision == "respond_clarify"`).

Reuses `InternalTools.ask_user_question()` (`app.agents.actions.
internal_tools.intrim_tools`) to build the `toolData` payload instead of
re-deriving the uuid/option-id normalization it already does — the only
reason this doesn't just go through `ToolExecutor.call_tool()` like a real
tool call is that no `Agent`/`ToolRegistry` exists yet at this point in the
request; the questions come straight from the intent LLM call instead of a
tool-calling turn.

Mid-run ask-user go/no-go (Multi-Agent Pipeline Fixes plan, Phase 2b):
NO-GO on `agent_loop_lib`'s blocking `HILStore.wait_for_response()` /
`clarify` checkpoint machinery for PipesHub's web path. That mechanism
(`agent/observability.py::handle_clarify`, wired up in `cli.py`/
`control_plane.py`) suspends the CURRENT process/task while awaiting an
answer — workable for a long-lived CLI/control-plane process, but a poor
fit for one stateless request-per-turn web worker (`runtime.hil_store` is
never set here; `PipesHubAgentFactory` doesn't register the library's
`clarify` tool at all). PipesHub's mid-run mechanism — `ask_user_question` tagged
`TAG_LIFECYCLE_TERMINAL` — ends THIS HTTP request (the pause) instead of
blocking on `hil_store.wait_for_response()`. The next request is a
resume: `factory.py` keeps the original Goal, injects the card answers
as a `ToolMessage` on the parked tool call, and `stream_bridge` runs
`agent.stream(..., _skip_start=True)` so the loop does not append a new
`UserMessage`. That is conversation-history resume, not in-process
suspension. A persistent `HILStore` would replace the second request
with a true coroutine resume; prefer that if it lands.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.agents.actions.internal_tools.intrim_tools import AskUserQuestionItemInput
    from app.agents.agent_loop.context import AgentContext
    from app.modules.agents.event_sink import EventSink

logger = logging.getLogger(__name__)


async def emit_pre_run_clarification(
    context: "AgentContext",
    user_intent: str,
    questions: list["AskUserQuestionItemInput"],
    *,
    event_sink: "EventSink",
) -> dict[str, Any]:
    """Emits the same `ask_user_question` SSE event the main agent's
    `internaltools.ask_user_question` tool produces mid-run
    (`hooks/ask_user_question.py`), followed by `answer_chunk`/`complete`
    events shaped like `RespondPipeline`/`_emit_error_response` produce —
    so the frontend and downstream conversation-history storage see an
    ordinary completed turn, just one that asked a question instead of
    answering.

    Returns the `completion_data` dict, matching `RespondPipeline.run()`'s
    return contract so `stream_bridge.py` can treat both paths uniformly.
    """
    from app.agents.actions.internal_tools.intrim_tools import (
        asked_questions,
        question_payload,
    )
    from app.agents.agent_loop.parked_turn import with_expiry

    questions = asked_questions(questions)
    # With no question there is no card to show, and the event would make
    # the client drop the clarifying text that follows.
    if context.has_ui_client and questions:
        tool_data = with_expiry(question_payload(user_intent, questions))
        for evt in context.formatter.ask_user_question(context, status="success", tool_data=tool_data):
            await event_sink.write(evt)

    clarifying_text = questions[0].question if questions else user_intent
    completion_data = await _emit_text_answer(context, clarifying_text, "Clarification Needed", event_sink=event_sink)
    context.tool_state["ask_user_question_emitted"] = True
    log_event(logger, "clarification.asked", questions=len(questions))
    return completion_data


async def emit_supplied_pre_run_card(
    context: "AgentContext",
    user_intent: str,
    questions: list[dict[str, Any]],
    *,
    event_sink: "EventSink",
) -> dict[str, Any]:
    """``emit_pre_run_clarification`` for a card the server builds: its options carry the ids and kinds the server
    supplied (``supplied_question_payload``), so an answer names the option it picked whatever the labels say.
    ``questions`` are already validated; the turn ends on the card as with any pre-run question."""
    from app.agents.actions.internal_tools.intrim_tools import supplied_question_payload
    from app.agents.agent_loop.parked_turn import with_expiry

    tool_data = with_expiry(supplied_question_payload(user_intent, questions))
    for evt in context.formatter.ask_user_question(context, status="success", tool_data=tool_data):
        await event_sink.write(evt)
    completion_data = await _emit_text_answer(
        context, questions[0]["question"], "Clarification Needed", event_sink=event_sink,
    )
    context.tool_state["ask_user_question_emitted"] = True
    log_event(logger, "clarification.asked", questions=len(questions))
    return completion_data


_ALREADY_ANSWERED = (
    "This question was already answered, maybe in another tab or window, so I haven't run it again. "
    "Reload the chat to see the reply."
)


async def emit_already_answered(context: "AgentContext", *, event_sink: "EventSink") -> dict[str, Any]:
    """Ends a turn whose answers are for a card that already got its reply, without running the
    agent: running it again would repeat that reply's work (a second ticket, a second message)."""
    log_event(logger, "clarification.already_answered")
    return await _emit_text_answer(context, _ALREADY_ANSWERED, "Already Answered", event_sink=event_sink)


async def _emit_text_answer(
    context: "AgentContext", text: str, match_type: str, *, event_sink: "EventSink",
) -> dict[str, Any]:
    # A question asked back, or a note that the card was already answered, is not an answer: nothing to be confident
    # about, so no confidence is shown with it (ANSWER-CONTRACT-FU-5, ADR-RUN-03 D3).
    completion_data: dict[str, Any] = {
        "answer": text,
        "citations": [],
        "confidence": None,
        "answerMatchType": match_type,
        # Nothing ran before it, or what did is named: without the list nobody could say so of this answer.
        "sourcesRead": sources_read_of_state(context.tool_state) or {"recordIds": [], "complete": True},
    }
    for evt in context.formatter.answer_delta(
        context, chunk=text, accumulated=text, citations=[], raw_length=len(text),
    ):
        await event_sink.write(evt)
    for evt in context.formatter.answer_final(context, completion_data=completion_data):
        await event_sink.write(evt)
    context.tool_state["response"] = text
    context.tool_state["completion_data"] = completion_data
    return completion_data


__all__ = ["emit_already_answered", "emit_pre_run_clarification", "emit_supplied_pre_run_card"]
