"""A direct transport fires its model's spend callbacks (``meters_model_spend``) around each call, with what a
LangChain call passes them: the prompt and invocation params before, the reply and reported usage after, and on a
stop the error and the text generated so far."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from app.agent_loop_lib.core.messages import AssistantMessage, TextPart, UserMessage
from app.agent_loop_lib.core.responses import (
    ModelResponse,
    StructuredResponse,
    TokenUsage,
)
from app.agent_loop_lib.core.streaming import (
    StreamCompleteEvent,
    StreamEvent,
    TextDeltaEvent,
)
from app.agent_loop_lib.core.tool_schema import ToolSchema
from app.agent_loop_lib.transport.base import LLMTransport
from app.agents.agent_loop.spend_callbacks import (
    SpendCallbacksTransport,
    _usage_metadata,
    with_spend_callbacks,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_USAGE = TokenUsage(input_tokens=120, output_tokens=30, cache_read_tokens=100, reasoning_tokens=10)
_TOOL = ToolSchema(name="search", description="Search.", input_schema={"type": "object", "properties": {}})


class _Recorder:
    meters_model_spend = True

    def __init__(self, *, raise_error: bool = False, fail_with: Exception | None = None) -> None:
        self.raise_error = raise_error
        self.fail_with = fail_with
        self.calls: list[tuple[str, Any, dict[str, Any]]] = []

    async def on_chat_model_start(self, serialized: dict, messages: list, **kwargs: object) -> None:
        self.calls.append(("start", messages, kwargs))
        if self.fail_with is not None:
            raise self.fail_with

    async def on_llm_end(self, response: object, **kwargs: object) -> None:
        self.calls.append(("end", response, kwargs))

    async def on_llm_error(self, error: BaseException, **kwargs: object) -> None:
        self.calls.append(("error", error, kwargs))


class _Tracer:
    """Any other callback: not fired by the direct transport."""


class _Model:
    def __init__(self, callbacks: list, max_tokens: int | None = None) -> None:
        self.callbacks = callbacks
        self.max_tokens = max_tokens


class _Provider(LLMTransport):
    def __init__(self, deltas: list[str], *, fail: Exception | None = None) -> None:
        self._deltas = deltas
        self._fail = fail
        self.closed = False

    @property
    def provider(self) -> str:
        return "openai"

    def _response(self) -> ModelResponse:
        return ModelResponse(message=AssistantMessage(content=[TextPart(text="".join(self._deltas))]), usage=_USAGE)

    async def complete(self, messages, tools=None, system=None, *args: object, **kwargs: object) -> ModelResponse:
        if self._fail is not None:
            raise self._fail
        return self._response()

    async def complete_structured(self, messages, output_schema, system=None, *a: object, **k: object) -> StructuredResponse:
        return StructuredResponse(data={"ok": True}, usage=_USAGE)

    async def stream(self, messages, tools=None, system=None, *args: object, **kwargs: object) -> AsyncIterator[StreamEvent]:
        try:
            for delta in self._deltas:
                yield TextDeltaEvent(delta=delta)
            if self._fail is not None:
                raise self._fail
            yield StreamCompleteEvent(response=self._response())
        finally:
            self.closed = True


def _metered(inner: LLMTransport, *callbacks: object, max_tokens: int | None = None) -> LLMTransport:
    return with_spend_callbacks(inner, _Model([_Tracer(), *callbacks], max_tokens=max_tokens))


def test_a_model_without_spend_callbacks_keeps_its_transport() -> None:
    inner = _Provider(["a"])
    assert with_spend_callbacks(inner, _Model([_Tracer()])) is inner
    assert with_spend_callbacks(inner, _Model(None)) is inner  # type: ignore[arg-type]
    assert isinstance(_metered(inner, _Recorder()), SpendCallbacksTransport)


@pytest.mark.asyncio
async def test_a_streamed_call_is_shown_to_the_callbacks_as_langchain_shows_it() -> None:
    recorder = _Recorder()
    transport = _metered(_Provider(["Hel", "lo"]), recorder, max_tokens=4096)

    events = [e async for e in transport.stream([UserMessage(content="hi")], [_TOOL], "Be brief.")]

    assert isinstance(events[-1], StreamCompleteEvent)
    (start, start_messages, start_kwargs), (end, result, end_kwargs) = recorder.calls
    assert (start, end) == ("start", "end")
    assert start_kwargs["run_id"] == end_kwargs["run_id"]
    (prompt,) = start_messages
    assert [(m.type, m.content) for m in prompt] == [("system", "Be brief."), ("human", "hi")]
    params = start_kwargs["invocation_params"]
    assert params["max_tokens"] == 4096
    assert params["tools"][0]["function"]["name"] == "search"
    (generation,) = result.generations[0]
    assert generation.text == "Hello"
    assert generation.message.usage_metadata == {
        "input_tokens": 120, "output_tokens": 30, "total_tokens": 150,
        "input_token_details": {"cache_read": 100, "cache_creation": 0}, "output_token_details": {"reasoning": 10},
    }


def test_a_cache_miss_the_provider_reported_stays_a_zero() -> None:
    usage = TokenUsage(input_tokens=120, output_tokens=30, cache_reported=True)

    assert _usage_metadata(usage)["input_token_details"] == {"cache_read": 0, "cache_creation": 0}


def test_a_cache_hit_reports_its_reads_and_writes() -> None:
    usage = TokenUsage(input_tokens=120, output_tokens=30, cache_read_tokens=90, cache_write_tokens=20, cache_reported=True)

    assert _usage_metadata(usage)["input_token_details"] == {"cache_read": 90, "cache_creation": 20}


def test_cache_counts_the_provider_did_not_report_stay_unknown() -> None:
    usage = TokenUsage(input_tokens=120, output_tokens=30)

    assert "input_token_details" not in _usage_metadata(usage)


def test_writes_kept_for_an_hour_keep_their_ttl_split() -> None:
    usage = TokenUsage(
        input_tokens=120, output_tokens=30, cache_write_tokens=50, cache_write_1h_tokens=40, cache_reported=True,
    )

    assert _usage_metadata(usage)["input_token_details"] == {
        "cache_read": 0, "cache_creation": 50, "ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 40,
    }


def test_writes_without_a_reported_hour_leave_the_ttl_split_out() -> None:
    usage = TokenUsage(input_tokens=120, output_tokens=30, cache_write_tokens=50, cache_reported=True)

    assert _usage_metadata(usage)["input_token_details"] == {"cache_read": 0, "cache_creation": 50}


@pytest.mark.asyncio
async def test_a_call_cap_is_the_one_the_call_sent() -> None:
    recorder = _Recorder()
    transport = _metered(_Provider(["a"]), recorder, max_tokens=4096)

    await transport.complete([UserMessage(content="hi")], max_output_tokens=256)

    assert recorder.calls[0][2]["invocation_params"]["max_tokens"] == 256
    assert recorder.calls[1][0] == "end"


@pytest.mark.asyncio
async def test_a_raising_callback_stops_the_call_before_it_is_sent() -> None:
    class Refused(Exception):
        pass

    inner = _Provider(["a"])
    veto = _Recorder(raise_error=True, fail_with=Refused())
    transport = _metered(inner, veto)

    with pytest.raises(Refused):
        await transport.complete([UserMessage(content="hi")])
    with pytest.raises(Refused):
        [e async for e in transport.stream([UserMessage(content="hi")])]
    assert not inner.closed  # the stream was never opened


@pytest.mark.asyncio
async def test_a_failing_callback_that_does_not_raise_errors_lets_the_call_through() -> None:
    broken = _Recorder(fail_with=RuntimeError("tracker down"))
    response = await _metered(_Provider(["a"]), broken).complete([UserMessage(content="hi")])
    assert response.usage == _USAGE


@pytest.mark.asyncio
async def test_a_stopped_stream_reports_a_cancellation_and_what_was_generated() -> None:
    recorder = _Recorder()
    inner = _Provider(["Hel", "lo", " world"])
    stream = _metered(inner, recorder).stream([UserMessage(content="hi")])

    assert (await anext(stream)).delta == "Hel"
    assert (await anext(stream)).delta == "lo"
    await stream.aclose()  # Stop Generation closes the stream

    assert inner.closed
    _, error, kwargs = recorder.calls[-1]
    assert isinstance(error, asyncio.CancelledError)
    assert kwargs["response"].generations[0][0].text == "Hello"
    assert kwargs["response"].generations[0][0].message.usage_metadata is None
    assert kwargs["run_id"] == recorder.calls[0][2]["run_id"]


@pytest.mark.asyncio
async def test_a_failed_call_reports_its_error_without_a_reply() -> None:
    recorder = _Recorder()
    boom = ConnectionError("reset")

    with pytest.raises(ConnectionError):
        [e async for e in _metered(_Provider(["a"], fail=boom), recorder).stream([UserMessage(content="hi")])]
    with pytest.raises(ConnectionError):
        await _metered(_Provider([], fail=boom), recorder).complete([UserMessage(content="hi")])

    errors = [c for c in recorder.calls if c[0] == "error"]
    assert [e for _, e, _ in errors] == [boom, boom]
    assert all(kw["response"] is None for _, _, kw in errors)
    assert not any(c[0] == "end" for c in recorder.calls)


@pytest.mark.asyncio
async def test_a_structured_call_reports_its_usage() -> None:
    recorder = _Recorder()
    await _metered(_Provider([]), recorder).complete_structured([UserMessage(content="hi")], {"type": "object"})

    _, result, _ = recorder.calls[-1]
    assert result.generations[0][0].message.usage_metadata["input_tokens"] == 120


@pytest.mark.asyncio
async def test_the_decorator_passes_the_providers_capabilities_through() -> None:
    inner = _Provider(["a"])
    transport = _metered(inner, _Recorder())
    assert transport.provider == inner.provider
    assert transport.model_name == inner.model_name
    assert transport.accepts_output_limit == inner.accepts_output_limit
    assert transport.accepts_cache_marks == inner.accepts_cache_marks
    assert transport.keep_provider_state() == inner.keep_provider_state()


@pytest.mark.asyncio
async def test_a_tool_set_is_converted_once_per_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.agent_loop import spend_callbacks

    converted: list[list[str]] = []
    real = spend_callbacks.convert_tool_schemas_to_langchain

    def convert(tools: list[ToolSchema]) -> list[dict]:
        converted.append([t.name for t in tools])
        return real(tools)

    monkeypatch.setattr(spend_callbacks, "convert_tool_schemas_to_langchain", convert)
    recorder = _Recorder()
    transport = _metered(_Provider(["a"]), recorder)
    other = ToolSchema(name="fetch", description="Fetch.", input_schema={"type": "object", "properties": {}})

    for tools in ([_TOOL], [_TOOL], [_TOOL, other]):
        await transport.complete([UserMessage(content="hi")], tools)

    assert converted == [["search"], ["search", "fetch"]]
    starts = [kw["invocation_params"]["tools"] for name, _, kw in recorder.calls if name == "start"]
    assert starts[0] == starts[1] and [t["function"]["name"] for t in starts[2]] == ["search", "fetch"]
