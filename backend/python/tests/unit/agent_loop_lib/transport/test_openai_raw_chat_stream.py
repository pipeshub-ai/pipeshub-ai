"""A streamed Chat Completions call reads the SSE chunks itself (`RawChatChunk`) instead of the SDK's per-chunk models,
and gives what the SDK's stream gives: the same text and calls (the text of chunks that arrive together as one delta),
final message, usage and stop reason, the same error for an `error` chunk, a non-2xx refused before any chunk, and an
Azure client left on the SDK's path."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import anyio
import httpx
import pytest

from app.agent_loop_lib.core.exceptions import TransportError
from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.core.tool_schema import ToolSchema
from app.agent_loop_lib.transport.openai import OpenAITransport
from harness_core.kernel.core.streaming import (
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolCallDeltaEvent,
    _joined,
)
from harness_core.models.transports.openai import _chat_text, _sse_payloads
from harness_core.testing.virtual_time import on_virtual_time

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_TOOL = ToolSchema(name="lookup", description="Look up.", input_schema={"type": "object", "properties": {}})


def _chunk(delta: dict[str, Any] | None = None, finish: str | None = None, usage: dict | None = None) -> dict:
    choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o",
            "choices": choices, "usage": usage}


_USAGE = {"prompt_tokens": 120, "completion_tokens": 9, "total_tokens": 129,
          "prompt_tokens_details": {"cached_tokens": 100}, "completion_tokens_details": {"reasoning_tokens": 4}}

TEXT = [
    _chunk({"role": "assistant", "content": ""}),
    _chunk({"reasoning_content": "thinking"}),
    _chunk({"content": "Hel"}),
    _chunk({"content": "lo"}),
    _chunk({}, finish="stop"),
    _chunk(usage=_USAGE),
]
TOOL = [
    _chunk({"role": "assistant", "tool_calls": [
        {"index": 0, "id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": ""}}]}),
    _chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{\"q\": "}}]}),
    _chunk({"tool_calls": [{"index": 0, "function": {"arguments": "\"x\"}"}}]}),
    _chunk({}, finish="tool_calls"),
    _chunk(usage=_USAGE),
]


def _sse(chunks: list[dict]) -> bytes:
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


def _transport(respond: Callable[[httpx.Request], httpx.Response], seen: list | None = None) -> OpenAITransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        return respond(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAITransport(api_key="sk-test", model="gpt-4o", base_url="http://llm.test/v1", http_client=client,
                           max_retries=0)


def _streaming(chunks: list[dict]) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _r: httpx.Response(200, content=_sse(chunks), headers={"content-type": "text/event-stream"})


async def _events(transport: OpenAITransport, *, sdk: bool, tools: list | None = None) -> list:
    if sdk:
        transport._open_chat_stream = lambda _kwargs: None  # type: ignore[method-assign]
    return [e async for e in transport.stream([UserMessage(content="hi")], tools)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("chunks", "tools"), [(TEXT, None), (TOOL, [_TOOL])], ids=["text", "tool-call"])
async def test_the_raw_stream_gives_what_the_sdk_stream_gives(chunks: list[dict], tools: list | None) -> None:
    raw_seen: list = []
    sdk_seen: list = []
    raw = await _events(_transport(_streaming(chunks), raw_seen), sdk=False, tools=tools)
    sdk = await _events(_transport(_streaming(chunks), sdk_seen), sdk=True, tools=tools)

    assert [e.model_dump() for e in _joined(raw)] == [e.model_dump() for e in _joined(sdk)]
    assert raw_seen == sdk_seen  # the same request body
    final = raw[-1].response
    assert final.usage.input_tokens == 120 and final.usage.cache_read_tokens == 100
    assert final.usage.reasoning_tokens == 4


@pytest.mark.asyncio
async def test_text_that_arrives_together_is_one_delta_and_nothing_else_is_joined() -> None:
    call = {"index": 0, "function": {"arguments": "{}"}}
    chunks = [
        _chunk({"role": "assistant", "content": "a"}), _chunk({"content": "b", "refusal": None}), _chunk({"content": "c"}),
        _chunk({"reasoning_content": "why", "content": "d"}), _chunk({"content": "e"}, usage={"prompt_tokens": 1}),
        _chunk({"content": "f"}), _chunk({"content": None, "tool_calls": [call]}), _chunk({"content": "g"}),
        _chunk({"content": "h"}), _chunk({"content": "i"}, finish="stop"),
    ]
    *deltas, end = await _events(_transport(_streaming(chunks)), sdk=False)

    assert deltas == [
        TextDeltaEvent(delta="abc"), ThinkingDeltaEvent(delta="why"), TextDeltaEvent(delta="d"), TextDeltaEvent(delta="e"),
        TextDeltaEvent(delta="f"), ToolCallDeltaEvent(index=0, arguments_delta="{}"), TextDeltaEvent(delta="gh"), TextDeltaEvent(delta="i"),
    ]
    assert end.response.message.text == "abcdefghi"
    assert end.response.usage.input_tokens == 1


@pytest.mark.asyncio
async def test_a_responses_stream_joins_what_adds_to_the_same_text() -> None:
    def delta(kind: str, text: str, index: int = 0) -> dict:
        return {"type": f"response.{kind}.delta", "output_index": index, "delta": text}

    def opened(index: int) -> dict:
        return {"type": "response.output_item.added", "output_index": index,
                "item": {"type": "function_call", "call_id": f"c{index}", "name": "lookup"}}

    output = [{"type": "message", "content": [{"type": "output_text", "text": "Hello"}]},
              *({"type": "function_call", "call_id": f"c{i}", "name": "lookup", "arguments": "{}"} for i in (1, 2))]
    chunks = [
        delta("reasoning_summary_text", "hm"), delta("reasoning_summary_text", "m"), delta("output_text", "Hel"), delta("output_text", "lo"),
        opened(1), delta("function_call_arguments", "{", 1), delta("function_call_arguments", "}", 1),
        opened(2), delta("function_call_arguments", "{", 2), delta("function_call_arguments", "}", 2),
        {"type": "response.completed", "response": {"status": "completed", "output": output,
                                                    "usage": {"input_tokens": 7, "output_tokens": 3}}},
    ]
    transport = _transport(_streaming(chunks))
    transport._defaults.use_responses_api = True
    *deltas, end = await _events(transport, sdk=False, tools=[_TOOL])

    assert deltas == [
        ThinkingDeltaEvent(delta="hmm"), TextDeltaEvent(delta="Hello"),
        ToolCallDeltaEvent(index=1, id="c1", name="lookup", arguments_delta=""), ToolCallDeltaEvent(index=1, arguments_delta="{}"),
        ToolCallDeltaEvent(index=2, id="c2", name="lookup", arguments_delta=""), ToolCallDeltaEvent(index=2, arguments_delta="{}"),
    ]
    assert end.response.message.text == "Hello" and [c.id for c in end.response.message.tool_calls] == ["c1", "c2"]


@pytest.mark.asyncio
async def test_the_raw_stream_is_the_one_taken_for_an_openai_client(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _transport(_streaming(TEXT))
    sdk_calls: list = []
    real = transport._client.chat.completions.create

    async def create(**kwargs: object) -> object:
        sdk_calls.append(kwargs)
        return await real(**kwargs)

    monkeypatch.setattr(transport._client.chat.completions, "create", create)
    await _events(transport, sdk=False)
    assert sdk_calls == []


@pytest.mark.asyncio
async def test_an_error_chunk_raises_as_the_sdk_stream_raises() -> None:
    chunks = [_chunk({"content": "par"}), {"error": {"message": "upstream overloaded", "type": "server_error"}}]
    errors = []
    for sdk in (False, True):
        with pytest.raises(TransportError) as caught:
            await _events(_transport(_streaming(chunks)), sdk=sdk)
        errors.append((str(caught.value), caught.value.retryable, caught.value.status_code))
    assert errors[0] == errors[1]
    assert "upstream overloaded" in errors[0][0]


@pytest.mark.asyncio
async def test_a_chunk_that_is_not_utf8_fails_the_stream() -> None:
    body = _sse([_chunk({"content": "MARK"})]).replace(b"MARK", b"\xed\xa0\x80")
    transport = _transport(lambda _r: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"}))
    with pytest.raises(Exception, match="utf-8"):
        await _events(transport, sdk=False)


@pytest.mark.asyncio
async def test_the_text_before_a_malformed_event_is_passed_on() -> None:
    body = _sse([_chunk({"content": "some "}), _chunk({"content": "text"})]) + b"data: [DONE]\n\n"
    body = body.replace(b"data: [DONE]", b"data: upstream request timeout", 1)
    stream = _transport(lambda _r: httpx.Response(200, content=body)).stream([UserMessage(content="hi")])

    assert await anext(stream) == TextDeltaEvent(delta="some text")
    with pytest.raises(TransportError):
        await anext(stream)


@pytest.mark.parametrize("odd", ['{"choices":[null]}', '{"choices":[{"delta":["x"]}]}', '{"choices":{"a":1}}'])
@pytest.mark.asyncio
async def test_the_text_before_an_event_of_an_odd_shape_is_passed_on(odd: str) -> None:
    body = _sse([_chunk({"content": "Hel"}), _chunk({"content": "lo"})]).replace(b"data: [DONE]\n\n", b"") + f"data: {odd}\n\n".encode()

    async def chunks() -> AsyncIterator[bytes]:
        yield body

    given = [data async for data in _sse_payloads(chunks(), _chat_text)]
    assert [given[0]["choices"][0]["delta"]["content"], given[1]] == ["Hello", json.loads(odd)]


@on_virtual_time
async def test_the_wait_for_the_end_of_the_body_does_not_cut_short_the_closing_of_the_connection() -> None:
    closed: list[float] = []

    async def body() -> AsyncIterator[bytes]:
        yield b"data: 1\n\ndata: [DONE]\n\n"
        await asyncio.sleep(0.04)
        with anyio.CancelScope(shield=True):  # as httpcore closes, and time runs out meanwhile
            await asyncio.sleep(0.04)
            closed.append(asyncio.get_running_loop().time())

    assert [data async for data in _sse_payloads(body(), lambda _: None)] == [1]
    assert closed == [0.08]


@pytest.mark.asyncio
async def test_a_refused_request_raises_before_any_chunk() -> None:
    refused = _transport(lambda _r: httpx.Response(500, json={"error": {"message": "boom", "type": "server_error"}}))
    stream = refused.stream([UserMessage(content="hi")])
    with pytest.raises(TransportError) as caught:
        await anext(stream)
    assert caught.value.status_code == 500


def test_an_azure_client_stays_on_the_sdk_path() -> None:
    import openai

    transport = _transport(_streaming(TEXT))
    transport._client = openai.AsyncAzureOpenAI(
        api_key="sk-test", api_version="2024-10-21", azure_endpoint="http://azure.test",
    )
    assert transport._open_chat_stream({"model": "gpt-4o", "messages": [], "stream": True}) is None
