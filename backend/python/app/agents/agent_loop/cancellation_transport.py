"""`CancellationAwareTransport`: races a `CancellationToken` against each
provider chunk for `LLMTransport` implementations that have no cancellation
wiring of their own.

`LangChainTransport.stream()` (`app/agents/agent_loop/langchain_transport.py`)
already does this inline for the `PIPESHUB_AGENT_TRANSPORT=langchain` arm.
This module gives the `PIPESHUB_AGENT_TRANSPORT=direct` SDK transports
(OpenAI, Azure OpenAI, Anthropic, Gemini -- `agent_loop_lib/transport/`) the
same behavior without teaching each of them PipesHub's `CancellationToken` --
mirroring how `image_guard.py::CappedImagesTransport` applies PipesHub's own
image policy to the same four transports from outside `agent_loop_lib`.

`complete()`/`complete_structured()` are single unchunked provider calls with
no intermediate point to check a token mid-call -- same reason
`LangChainTransport` only wires its check into `stream()` -- so both are
delegated unchanged here too.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.core.messages import AssistantMessage, TextPart
from app.agent_loop_lib.core.responses import ModelResponse, StopReason, TokenUsage
from app.agent_loop_lib.core.streaming import StreamCompleteEvent, TextDeltaEvent
from app.agent_loop_lib.transport.base import LLMTransport
from harness_core.kernel.core.streaming import batches
from harness_core.models.output_bound import output_limit

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.agent_loop_lib.core.context import CancellationToken
    from app.agent_loop_lib.core.messages import Message
    from app.agent_loop_lib.core.responses import StructuredResponse
    from app.agent_loop_lib.core.streaming import StreamEvent
    from app.agent_loop_lib.core.tool_schema import ToolChoice, ToolSchema

logger = logging.getLogger(__name__)

__all__ = ["CancellationAwareTransport", "with_cancellation"]


class CancellationAwareTransport(LLMTransport):
    """Decorates any `LLMTransport`, racing `token.wait()` against each
    `stream()` chunk so a cooperative Stop Generation cancel interrupts a
    provider mid-response instead of only at the next PRE_TURN/per-tool-call
    guard.
    """

    def __init__(self, inner: LLMTransport, token: "CancellationToken") -> None:
        self._inner = inner
        self._token = token

    @property
    def provider(self) -> str:
        return self._inner.provider

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def accepts_output_limit(self) -> bool:
        return self._inner.accepts_output_limit

    async def complete(
        self,
        messages: "list[Message]",
        tools: "list[ToolSchema] | None" = None,
        system: str | None = None,
        model: str | None = None,
        thinking_budget: int | None = None,
        effort: str | None = None,
        system_blocks: "list[str] | None" = None,
        max_output_tokens: int | None = None,
        *,
        tool_choice: "ToolChoice | None" = None,
    ) -> "ModelResponse":
        return await self._inner.complete(
            messages, tools, system, model, thinking_budget, effort, system_blocks,
            **output_limit(max_output_tokens),
            **({"tool_choice": tool_choice} if tool_choice else {}),
        )

    async def complete_structured(
        self,
        messages: "list[Message]",
        output_schema: dict[str, Any],
        system: str | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> "StructuredResponse":
        return await self._inner.complete_structured(
            messages, output_schema, system, model, **output_limit(max_output_tokens),
        )

    async def stream(
        self,
        messages: "list[Message]",
        tools: "list[ToolSchema] | None" = None,
        system: str | None = None,
        model: str | None = None,
        thinking_budget: int | None = None,
        effort: str | None = None,
        system_blocks: "list[str] | None" = None,
        max_output_tokens: int | None = None,
        *,
        tool_choice: "ToolChoice | None" = None,
    ) -> "AsyncIterator[StreamEvent]":
        if self._token.is_cancelled:
            yield self._cancelled("")
            return
        events = self._inner.stream(
            messages, tools, system, model, thinking_budget, effort, system_blocks,
            **output_limit(max_output_tokens),
            **({"tool_choice": tool_choice} if tool_choice else {}),
        )
        text_parts: list[str] = []
        finished = False
        try:
            # One task reads the whole reply and the token cancels it once: that is what ends a stream
            # whose provider stalls between chunks, and what actually stops the provider from
            # generating tokens nobody will read.
            async with contextlib.aclosing(batches(events, stop=self._token.wait)) as arrived:
                async for some in arrived:
                    for event in some:
                        if finished or self._token.is_cancelled:
                            break
                        finished = isinstance(event, StreamCompleteEvent)
                        if isinstance(event, TextDeltaEvent):
                            text_parts.append(event.delta)
                        yield event
                    # No return after `StreamCompleteEvent`: it would cancel the reader while it hands
                    # the connection back for the next call.
        except Exception:
            # The reply is whole, or nobody waits for it any more.
            if not finished and not self._token.is_cancelled:
                raise
        # `StreamCompleteEvent` is terminal -- exactly one per `stream()` call, also when `cancel()`
        # comes right after it.
        if self._token.is_cancelled and not finished:
            yield self._cancelled("".join(text_parts))

    def _cancelled(self, text: str) -> StreamCompleteEvent:
        """The end of a stopped reply: the text so far and no tool calls (any in-progress call's
        arguments are truncated mid-JSON and would corrupt `Agent.step()`'s tool-dispatch loop)."""
        return StreamCompleteEvent(
            response=ModelResponse(
                message=AssistantMessage(content=[TextPart(text=text)] if text else []),
                usage=TokenUsage(),
                stop_reason=StopReason.CANCELLED,
                model=self._inner.model_name,
            ),
        )


def with_cancellation(
    transport: LLMTransport, token: "CancellationToken | None",
) -> LLMTransport:
    """`transport` with cooperative cancellation applied, or unchanged when
    no token is wired (e.g. a sub-agent call built without one) -- same
    "no policy configured behaves exactly as before" rule
    `image_guard.py::with_image_cap` follows for the image cap.
    """
    if token is None:
        return transport
    return CancellationAwareTransport(transport, token)
