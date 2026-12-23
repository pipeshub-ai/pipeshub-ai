"""POST_MODEL "completion gate": recovers from a model response that ends the
run without an answer (empty, or only "I am searching for ..." with no tool
call) by injecting a nudge that asks the model to either call a tool or
provide a text answer.

Uses the `recovery_message` mechanism `truncation_recovery.py` already
established for POST_MODEL: set it, and `Agent.step()` injects it and
`continue`s instead of succeeding.
"""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.core.messages import AssistantMessage, UserMessage
from app.agent_loop_lib.core.scope import StateSlot
from app.agent_loop_lib.hooks.middleware.context import ModelResponseContext
from app.utils.confidence_trailer import parse_confidence_from_answer

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.agent_loop_lib.hooks.middleware.pipeline import Next
    from app.agents.agent_loop.context import AgentContext

__all__ = ["completion_gate", "is_only_a_promise", "restore_gate_state"]

_DEFAULT_MAX_NUDGES = 2

# Worded as a request, not a bracketed "[System: ...]" command: Azure's content
# filter rejects imperative notes injected as user messages mid-run, while the
# same ask phrased as a request passes.
_EMPTY_RESPONSE_NUDGE = (
    "Your last reply came through empty. Please continue: call a tool if you "
    "need more information, or reply with your answer as plain text."
)
_PROMISE_NUDGE = (
    "Your last reply said what you are about to do, but no tool was called, so "
    "nothing has happened yet. Please call the tool now, or reply with your "
    "full answer as plain text."
)

# The turn of a run whose promise was last nudged.
_PROMISE_NUDGED_TURN: StateSlot[int | None] = StateSlot(
    key="completion_gate.promise_nudged_turn", default_factory=lambda: None,
)

_MAX_PROMISE_CHARS = 400

# shortcut: English only, widen when a promise in another language is seen ending a run.
_PROMISE_SENTENCE = re.compile(
    r"(?:(?:sure|okay|ok|certainly|of course|great|got it)[,!]?\s+)?(?:first,?\s+)?"
    r"(?:i\s+am|i'm|i\s+will|i'll|let\s+me)\s+"
    r"(?:(?:now|first|then|also|just|currently|going\s+to|start\s+by|starting\s+by)\s+)*"
    r"(?:search|look(?:ing)?\s+(?:(?:this|that|it|them)\s+up|for|up|into|through|at)|check|find|fetch|gather|research|retriev"
    r"|quer(?:y|ies)|brows|investigat|pull(?:ing)?\s+up)\w*\b.*",
    re.IGNORECASE | re.DOTALL,
)
_FILLER_SENTENCE = re.compile(
    r"(?:sure|okay|ok|certainly|of course|great|got it|(?:just )?(?:one|a) moment(?:,? please)?|please wait)",
    re.IGNORECASE,
)


def is_only_a_promise(text: str) -> bool:
    """Whether every sentence only announces work to come, so the reply answers nothing."""
    answer, _confidence = parse_confidence_from_answer(text)
    normalized = answer.strip().replace("\u2019", "'")
    if not normalized or len(normalized) > _MAX_PROMISE_CHARS or "?" in normalized:
        return False
    sentences = [s.rstrip(".!:\u2026 ") for s in re.split(r"(?<=[.!:\u2026])\s+|\n+", normalized)]
    promises = [bool(_PROMISE_SENTENCE.fullmatch(s)) for s in sentences]
    return any(promises) and all(
        promise or _FILLER_SENTENCE.fullmatch(s) for promise, s in zip(promises, sentences, strict=True)
    )


def _response_text(message: object) -> str:
    if isinstance(message, AssistantMessage):
        return message.text
    return ""


def restore_gate_state(context: "AgentContext", events: "Iterable[Any]") -> None:
    """The nudge budget from the nudges a durable run journaled (each an injected
    user message whose content hash is its text's), so a resumed attempt nudges
    exactly as an uninterrupted one would."""
    nudges = {
        f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"
        for text in (_EMPTY_RESPONSE_NUDGE, _PROMISE_NUDGE)
    }
    context.completion_gate_nudges = sum(
        1
        for e in events
        if e.type == "message.completed"
        and (e.data or {}).get("injected")
        and (e.data or {}).get("role") == "user"
        and ((e.data or {}).get("textRef") or {}).get("hash") in nudges
    )


def completion_gate(context: "AgentContext", *, max_nudges: int = _DEFAULT_MAX_NUDGES):
    """POST_MODEL middleware factory. Nudges the model when it produces an
    empty response or only a promise of work (no tool calls). `context` is the SAME
    `AgentContext` threaded through the whole request (top-level agent +
    every spawned domain-agent child), so `completion_gate_nudges` is
    tracked tree-wide, not per-agent."""

    async def _middleware(ctx: ModelResponseContext, next_fn: "Next") -> None:
        await next_fn()

        if ctx.tool_calls or getattr(ctx.response, "truncated", False):
            return

        text = _response_text(ctx.response)
        promised = ctx.recovery_message is None and is_only_a_promise(text)

        if text.strip() and not promised:
            return

        # Asked to act, the model gave the promise again: it is the answer ("I'll check it", a reply it was asked to write).
        run = ctx.scope.run if ctx.scope is not None else None
        if promised and run is not None and run.get(_PROMISE_NUDGED_TURN) == ctx.turn_index - 1:
            return

        if context.completion_gate_nudges >= max_nudges:
            return
        context.completion_gate_nudges += 1
        ctx.recovery_message = UserMessage(
            content=_PROMISE_NUDGE if promised else _EMPTY_RESPONSE_NUDGE, injected=True,
        )
        if promised:
            ctx.discard_text = True
            if run is not None:
                run.set(_PROMISE_NUDGED_TURN, ctx.turn_index)

    return _middleware
