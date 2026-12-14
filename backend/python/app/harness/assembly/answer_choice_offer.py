"""The block of answer choices a durable run may end with (the carrier of ``edition_services.answer_choices``).

Offered only when the run made no call that is not classified read-only, decided from the calls its journal holds (so a
resumed attempt cannot lose one) and from the run's own registry; a call whose tool the registry does not hold counts as
not read-only. Never offered by a run that is itself a re-answer, nor for a reply to a question card. What the extension
returns is checked whole (``parse_answer_choices``): anything that does not hold up offers no block. The block is ids and
a label; it is kept with the run, never sent to the model.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.agents.agent_loop.answer_choices import (
    AnswerChoiceContext,
    AnsweredTurn,
    calls_were_read_only,
    parse_answer_choices,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pydantic import JsonValue

    from app.harness.assembly.context import RunContext
    from harness_core.kernel.durable.ports import RunEnding
    from harness_core.logs import HarnessLog

_CARD_REPLY_PREFIX = "User selections:"


def answer_choice_offer(
    run: RunContext,
    registry: Any,  # noqa: ANN401 - the run's ToolRegistry
    state: Any,  # noqa: ANN401 - the request's state mapping (the loop's ``tool_state``)
    log: HarnessLog,
) -> Callable[[RunEnding], Awaitable[dict[str, JsonValue] | None]]:
    async def offer(ending: RunEnding) -> dict[str, JsonValue] | None:
        # Imported here: the seam module imports this package's types lazily.
        from app import edition_services

        answer = ending.answer if ending.answer is not None else (ending.texts[-1] if ending.texts else "")
        question = run.query.strip()
        if (
            ending.outcome != "answered"
            or not answer.strip()
            or not question
            or question.startswith(_CARD_REPLY_PREFIX)
            or run.answer_choice is not None
            or not calls_were_read_only((call.name for call in ending.tool_calls), registry)
        ):
            return None
        turn = AnswerChoiceContext(
            org_id=run.org_id,
            user_id=run.actor_id,
            conversation_id=run.session_id,
            question=run.query,
            chosen=None,
            state=state,
        )
        try:
            offered = await edition_services.answer_choices(turn, AnsweredTurn(answer))
        except Exception as exc:
            log.warning("answer_choices.failed", errorType=type(exc).__name__)
            return None
        if offered is None:
            return None
        block = parse_answer_choices(offered)
        if block is None:
            log.warning("answer_choices.invalid")
            return None
        return block.to_wire()

    return offer
