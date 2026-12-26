"""A streamed Chat Completions call reads the SSE chunks itself (`RawChatChunk`) instead of the SDK's per-chunk models,
and gives what the SDK's stream gives: the same deltas, final message, usage and stop reason, the same error for an
`error` chunk, a non-2xx refused before any chunk, and an Azure client left on the SDK's path."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.agent_loop_lib.core.exceptions import TransportError
from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.core.tool_schema import ToolSchema
from app.agent_loop_lib.transport.openai import OpenAITransport

if TYPE_CHECKING:
    from collections.abc import Callable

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

    assert [e.model_dump() for e in raw] == [e.model_dump() for e in sdk]
    assert raw_seen == sdk_seen  # the same request body
    final = raw[-1].response
    assert final.usage.input_tokens == 120 and final.usage.cache_read_tokens == 100
    assert final.usage.reasoning_tokens == 4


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
