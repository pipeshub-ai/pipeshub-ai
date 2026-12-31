"""A direct transport's calls, shown to the model's spend callbacks as a LangChain call shows them.

A LangChain callback that must see every call of its model (``meters_model_spend``, see ``direct_transport.py``) fires
only on LangChain calls, so a model carrying one used to stay on the LangChain transport. ``SpendCallbacksTransport``
fires those callbacks around a direct SDK transport's calls with what LangChain passes them:

- before the call, ``on_chat_model_start`` with the call's messages and its invocation params (tools and output cap);
  a callback with ``raise_error`` set stops the call by raising, as it does on LangChain;
- after it, ``on_llm_end`` with the reply and the usage the provider reported;
- when it fails, ``on_llm_error`` with the error; a call stopped while streaming (Stop Generation closes the stream,
  or the reader's task is cancelled) passes a cancellation error and the text generated so far as ``response``, so a
  callback can count what the provider already produced.

Only the callbacks that meter spend are fired here: the LangChain transport stays the path for everything else
LangChain callbacks do.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from app.agent_loop_lib.core.messages import TextPart
from app.agent_loop_lib.core.streaming import StreamCompleteEvent, TextDeltaEvent
from app.agent_loop_lib.transport.base import LLMTransport
from app.agents.agent_loop.converters import (
    convert_messages_to_langchain,
    convert_tool_schemas_to_langchain,
)
from app.services.llm_gateway.model_budget import (
    BudgetTap,
    budget_for,
    classes_enabled,
    tap_of,
)
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from app.agent_loop_lib.core.messages import Message
    from app.agent_loop_lib.core.responses import (
        ModelResponse,
        StructuredResponse,
        TokenUsage,
    )
    from app.agent_loop_lib.core.streaming import StreamEvent
    from app.agent_loop_lib.core.tool_schema import ToolSchema

logger = logging.getLogger(__name__)

__all__ = ["SpendCallbacksTransport", "beneath_callbacks", "counted_transport", "spend_callbacks", "with_spend_callbacks"]

# The output caps a model is configured with, by the names LangChain's invocation params use.
_OUTPUT_CAP_ATTRS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


def spend_callbacks(llm: Any) -> list[Any]:  # noqa: ANN401 - any LangChain model
    """The callbacks of ``llm`` that must see every call (``meters_model_spend``), in the order it runs them."""
    callbacks = getattr(llm, "callbacks", None)
    handlers = getattr(callbacks, "handlers", callbacks) or []
    try:
        return [h for h in handlers if getattr(h, "meters_model_spend", False) is True]
    except TypeError:
        return []


def _configured_output_cap(llm: Any) -> dict[str, int]:  # noqa: ANN401 - any LangChain model
    for name in _OUTPUT_CAP_ATTRS:
        value = getattr(llm, name, None)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return {name: value}
    return {}


def _usage_metadata(usage: TokenUsage) -> dict[str, Any]:
    """``usage`` as LangChain's ``UsageMetadata``: input counts every prompt token, cache reads and writes included."""
    metadata: dict[str, Any] = {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.input_tokens + usage.output_tokens,
    }
    # Cache counts that are facts (``cache_known``) pass through, zeros included: a reported 0 is a miss, while
    # counts the provider did not report stay out, so they read as unknown rather than as a miss.
    if usage.cache_known:
        input_details = {"cache_read": usage.cache_read_tokens, "cache_creation": usage.cache_write_tokens}
        hour = min(usage.cache_write_1h_tokens, usage.cache_write_tokens)
        # The TTL split only when the provider reported writes kept for an hour, so the hour is priced at its own
        # rate. Without it the split stays out, and a callback may still read every write as the model's configured
        # TTL, as it does for a LangChain call.
        if hour:
            input_details["ephemeral_5m_input_tokens"] = usage.cache_write_tokens - hour
            input_details["ephemeral_1h_input_tokens"] = hour
        metadata["input_token_details"] = input_details
    if usage.reasoning_tokens:
        metadata["output_token_details"] = {"reasoning": usage.reasoning_tokens}
    return metadata


# shortcut: text only (no tool-call arguments or reasoning), so a usage estimate made without reported usage under-counts a tool-call turn; add them if estimates matter.
def _reply_text(response: ModelResponse) -> str:
    return "".join(p.text for p in response.message.content if isinstance(p, TextPart))


def _result(text: str, usage: TokenUsage | None = None) -> LLMResult:
    reported = usage is not None and (usage.input_tokens or usage.output_tokens)
    message = AIMessage(content=text, usage_metadata=_usage_metadata(usage) if reported else None)
    return LLMResult(generations=[[ChatGeneration(message=message)]])


def _log_failed(callback: object, step: str, exc: Exception) -> None:
    # Without its text: a callback's error can quote the messages it was handed.
    log_failure(logger, "spend_callback.failed", exc, include_error_text=False, callback=type(callback).__name__, step=step)


class SpendCallbacksTransport(LLMTransport):
    """Decorates a direct ``LLMTransport``, firing ``callbacks`` (a model's spend callbacks) around each call."""

    def __init__(self, inner: LLMTransport, callbacks: Sequence[Any], *, invocation_params: dict[str, Any]) -> None:
        self._inner = inner
        self._callbacks = list(callbacks)
        self._params = dict(invocation_params)
        # The tools as LangChain passes them, by tool names: one name is one tool within a request, so a set of names
        # converts the same every call (as `LangChainTransport` keys its tool binding).
        self._tools: dict[tuple[str, ...], list[dict[str, Any]]] = {}

    @property
    def provider(self) -> str:
        return self._inner.provider

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def accepts_cache_marks(self) -> bool:
        return self._inner.accepts_cache_marks

    @property
    def accepts_output_limit(self) -> bool:
        return self._inner.accepts_output_limit

    def keep_provider_state(self) -> bool:
        return self._inner.keep_provider_state()

    @property
    def provider_state_wire(self) -> str | None:
        return self._inner.provider_state_wire

    @property
    def honoured_call_options(self) -> frozenset[str]:
        return self._inner.honoured_call_options

    async def _start(
        self, messages: list[Message], system: str | None, tools: list[ToolSchema] | None, kwargs: dict[str, Any],
    ) -> UUID:
        run_id = uuid4()
        params = dict(self._params)
        if tools:
            names = tuple(t.name for t in tools)
            converted = self._tools.get(names)
            if converted is None:
                converted = self._tools[names] = convert_tool_schemas_to_langchain(tools)
            params["tools"] = converted
        cap = kwargs.get("max_output_tokens")
        if isinstance(cap, int) and cap > 0:
            params["max_tokens"] = cap
        prompt = [convert_messages_to_langchain(messages, system)]
        for callback in self._callbacks:
            try:
                await callback.on_chat_model_start({}, prompt, run_id=run_id, invocation_params=params)
            except Exception as e:
                if getattr(callback, "raise_error", False):
                    raise
                _log_failed(callback, "call_start", e)
        return run_id

    async def _end(self, run_id: UUID, response: ModelResponse) -> None:
        result = _result(_reply_text(response), response.usage)
        for callback in self._callbacks:
            try:
                await callback.on_llm_end(result, run_id=run_id)
            except Exception as e:
                _log_failed(callback, "call_end", e)

    async def _error(self, run_id: UUID, error: BaseException, generated: str) -> None:
        stopped = isinstance(error, (asyncio.CancelledError, GeneratorExit))
        reported = asyncio.CancelledError() if stopped else error
        response = _result(generated) if stopped else None
        for callback in self._callbacks:
            try:
                await callback.on_llm_error(reported, run_id=run_id, response=response)
            except Exception as e:
                _log_failed(callback, "call_error", e)

    async def complete(
        self, messages: list[Message], tools: list[ToolSchema] | None = None, system: str | None = None,
        *args: Any, **kwargs: Any,  # noqa: ANN401 - forwarded as given
    ) -> ModelResponse:
        run_id = await self._start(messages, system, tools, kwargs)
        try:
            response = await self._inner.complete(messages, tools, system, *args, **kwargs)
        except BaseException as exc:
            await self._error(run_id, exc, "")
            raise
        await self._end(run_id, response)
        return response

    async def _end_structured(self, run_id: UUID, response: StructuredResponse) -> None:
        result = _result("", response.usage)
        for callback in self._callbacks:
            try:
                await callback.on_llm_end(result, run_id=run_id)
            except Exception as e:
                _log_failed(callback, "call_end", e)

    async def complete_structured(
        self, messages: list[Message], output_schema: dict[str, Any], system: str | None = None,
        *args: Any, **kwargs: Any,  # noqa: ANN401 - forwarded as given
    ) -> StructuredResponse:
        run_id = await self._start(messages, system, None, kwargs)
        try:
            response = await self._inner.complete_structured(messages, output_schema, system, *args, **kwargs)
        except BaseException as exc:
            await self._error(run_id, exc, "")
            raise
        await self._end_structured(run_id, response)
        return response

    async def stream(
        self, messages: list[Message], tools: list[ToolSchema] | None = None, system: str | None = None,
        *args: Any, **kwargs: Any,  # noqa: ANN401 - forwarded as given
    ) -> AsyncIterator[StreamEvent]:
        run_id = await self._start(messages, system, tools, kwargs)
        generated: list[str] = []
        ended = False
        events = self._inner.stream(messages, tools, system, *args, **kwargs).__aiter__()
        try:
            async for event in events:
                if isinstance(event, TextDeltaEvent):
                    generated.append(event.delta)
                elif isinstance(event, StreamCompleteEvent):
                    ended = True
                    await self._end(run_id, event.response)
                yield event
        except BaseException as exc:
            if not ended:
                await self._error(run_id, exc, "".join(generated))
            raise
        finally:
            # Closing this stream (Stop Generation) must close the provider's, which stops it generating.
            aclose = getattr(events, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):  # the call's own outcome is what the caller gets
                    await aclose()
        if not ended:  # a stream that stopped without its final event was cut off
            await self._error(run_id, asyncio.CancelledError(), "".join(generated))


class CountedTransport(SpendCallbacksTransport):
    """Counts a direct transport's calls in the model's shared budget (``llm_gateway.model_budget``). The messages are not looked
    at, let alone converted: a call costs a chat turn nothing."""

    def __init__(self, inner: LLMTransport, tap: BudgetTap) -> None:
        super().__init__(inner, [], invocation_params={})
        self.budget_tap = tap

    async def _start(
        self, messages: list[Message], system: str | None, tools: list[ToolSchema] | None, kwargs: dict[str, Any],
    ) -> UUID:
        run_id = uuid4()
        self.budget_tap.begin(run_id)
        return run_id

    async def _end(self, run_id: UUID, response: ModelResponse | StructuredResponse) -> None:
        usage = response.usage
        self.budget_tap.end(run_id, None if usage is None else usage.input_tokens + usage.output_tokens)

    _end_structured = _end

    async def _error(self, run_id: UUID, error: BaseException, generated: str) -> None:
        self.budget_tap.fail(run_id, error)


def beneath_callbacks(transport: LLMTransport | None) -> LLMTransport | None:
    """The provider's own transport under the decorators of this module, for a caller that treats one provider differently."""
    while isinstance(transport, SpendCallbacksTransport):
        transport = transport._inner
    return transport


def counted_transport(transport: LLMTransport, provider: str, config: dict[str, Any], model_name: str) -> LLMTransport:
    """``transport`` counted in the budget of the model it was built for, where no LangChain model carries the callback."""
    return CountedTransport(transport, BudgetTap(budget_for(provider, config, model_name))) if classes_enabled() else transport


def with_spend_callbacks(transport: LLMTransport, llm: Any) -> LLMTransport:  # noqa: ANN401 - any LangChain model
    """``transport`` firing ``llm``'s spend callbacks and counted in its budget, or unchanged when it has neither."""
    tap = tap_of(llm)
    if tap is not None:
        transport = CountedTransport(transport, tap)
    callbacks = spend_callbacks(llm)
    if not callbacks:
        return transport
    return SpendCallbacksTransport(transport, callbacks, invocation_params=_configured_output_cap(llm))
