"""`LedgerTransport` passes the output limit through: a wrapper that hid it would send every call it wraps unbounded."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

import pytest

from app.modules.agents.privacy.ledger import NOOP_LEDGER
from app.modules.agents.privacy.transport import LedgerTransport
from harness_core.kernel.core.messages import AssistantMessage, TextPart, UserMessage
from harness_core.kernel.core.responses import (
    ModelResponse,
    StopReason,
    StructuredResponse,
    TokenUsage,
)
from harness_core.kernel.core.streaming import StreamCompleteEvent
from harness_core.models.transports.base import LLMTransport

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from harness_core.kernel.core.streaming import StreamEvent

_MESSAGES = [UserMessage(content="hi")]
_RESPONSE = ModelResponse(
    message=AssistantMessage(content=[TextPart(text="ok")]),
    usage=TokenUsage(),
    stop_reason=StopReason.END_TURN,
    model="m",
)


class _Inner(LLMTransport):
    def __init__(self, *, accepts: bool) -> None:
        self._accepts = accepts
        self.limits: list[int | None] = []

    @property
    @override
    def provider(self) -> str:
        return "p"

    @property
    @override
    def model_name(self) -> str:
        return "m"

    @property
    @override
    def accepts_output_limit(self) -> bool:
        return self._accepts

    @override
    async def complete(self, messages: Any, *args: Any, **kwargs: Any) -> ModelResponse:
        self.limits.append(kwargs.get("max_output_tokens"))
        return _RESPONSE

    @override
    async def complete_structured(self, messages: Any, output_schema: Any, *args: Any, **kwargs: Any) -> StructuredResponse:
        self.limits.append(kwargs.get("max_output_tokens"))
        return StructuredResponse(data={})

    @override
    async def stream(self, messages: Any, *args: Any, **kwargs: Any) -> AsyncIterator[StreamEvent]:
        self.limits.append(kwargs.get("max_output_tokens"))
        yield StreamCompleteEvent(response=_RESPONSE)


@pytest.mark.parametrize("accepts", [True, False])
def test_the_capability_is_the_inner_transports(accepts: bool) -> None:
    assert LedgerTransport(_Inner(accepts=accepts), NOOP_LEDGER).accepts_output_limit is accepts


async def test_the_limit_reaches_the_inner_transport_on_every_call() -> None:
    inner = _Inner(accepts=True)
    transport = LedgerTransport(inner, NOOP_LEDGER)

    await transport.complete(_MESSAGES, max_output_tokens=101)
    await transport.complete_structured(_MESSAGES, {"type": "object"}, max_output_tokens=102)
    _ = [event async for event in transport.stream(_MESSAGES, max_output_tokens=103)]

    assert inner.limits == [101, 102, 103]
