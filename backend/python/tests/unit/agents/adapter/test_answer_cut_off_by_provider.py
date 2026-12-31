"""A reply whose stream closed halfway, on the Responses API and on every wire that has a LangChain client of its own.

Each client is the real one with only its connection faked. Its last words on the wire say that a reply ended; without
them the same reply is a cut one. A request need not name its model: the client then says itself which model it asks.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.agent_loop_lib.core.exceptions import TransportError
from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.core.streaming import StreamCompleteEvent
from app.agents.agent_loop.langchain_transport import LangChainTransport

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from langchain_core.language_models import BaseChatModel

_WORDS = ("The deploy failed ", "because of a lock.")
_TEXT = "".join(_WORDS)
_USAGE = {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}

# How a reply ends on the wire: with its reason, with its usage only, or not at all.
WHOLE, USAGE_ONLY, CUT = "whole", "usage only", "cut"


def _server(bodies: list[bytes], kind: str = "text/event-stream") -> httpx.AsyncClient:
    """Answers each request with the next body."""
    replies = iter(bodies)
    return httpx.AsyncClient(base_url="http://models.example", transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, headers={"content-type": kind}, content=next(replies)),
    ))


def _events(rows: list[dict[str, Any]], *, named: bool = False) -> bytes:
    return "".join((f"event: {r['type']}\n" if named else "") + f"data: {json.dumps(r)}\n\n" for r in rows).encode()


def _chat_completions(end: str) -> list[dict[str, Any]]:
    frame = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    rows = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": w}, "finish_reason": None}]} for w in _WORDS]
    if end != CUT:
        reason = "stop" if end == WHOLE else None
        last = {"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": reason}
        rows.append({"choices": [last], "usage": _USAGE, "x_groq": {"id": "r", "usage": _USAGE}})
    return [{**frame, **row} for row in rows]


def _openai_responses(*ends: str) -> BaseChatModel:
    from langchain_openai import ChatOpenAI

    def body(end: str) -> bytes:
        where = {"output_index": 0, "content_index": 0, "item_id": "msg"}
        rows: list[dict[str, Any]] = [{"type": "response.output_text.delta", **where, "delta": word} for word in _WORDS]
        if end == WHOLE:
            text = {"type": "output_text", "text": _TEXT, "annotations": []}
            message = {"id": "msg", "type": "message", "role": "assistant", "status": "completed", "content": [text]}
            rows.append({"type": "response.completed", "response": {
                "id": "resp", "object": "response", "created_at": 1, "model": "m", "status": "completed", "output": [message],
            }})
        return _events(rows, named=True)

    http = _server([body(end) for end in ends])
    return ChatOpenAI(
        model="gpt-5.5", base_url="http://models.example/v1", api_key="k", max_retries=0, use_responses_api=True,
        http_async_client=http,
    )


def _groq(*ends: str) -> BaseChatModel:
    from langchain_groq import ChatGroq

    http = _server([_events(_chat_completions(end)) for end in ends])
    return ChatGroq(model="llama-3.3-70b-versatile", api_key="k", max_retries=0, http_async_client=http)


def _mistral(*ends: str) -> BaseChatModel:
    from langchain_mistralai import ChatMistralAI

    model = ChatMistralAI(model="mistral-large-latest", api_key="k", max_retries=0)
    model.async_client = _server([_events(_chat_completions(end)) for end in ends])
    return model


def _fireworks(*ends: str) -> BaseChatModel:
    from fireworks import AsyncFireworks
    from langchain_fireworks import ChatFireworks

    http = _server([_events(_chat_completions(end)) for end in ends])
    model = ChatFireworks(model="accounts/fireworks/models/m", api_key="k", max_retries=0)
    model.async_client = AsyncFireworks(api_key="k", http_client=http).chat.completions
    return model


def _ollama(*ends: str, url: str = "http://models.example") -> BaseChatModel:
    from langchain_ollama import ChatOllama

    def body(end: str) -> bytes:
        rows = [{"message": {"role": "assistant", "content": word}, "done": False} for word in _WORDS]
        if end == WHOLE:
            counts = {"prompt_eval_count": 3, "eval_count": 5}
            rows.append({"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop", **counts})
        return b"".join(json.dumps({"model": "m", "created_at": "2026-01-01T00:00:00Z", **row}).encode() + b"\n" for row in rows)

    model = ChatOllama(model="llama3.3", base_url=url)
    model._async_client._client = _server([body(end) for end in ends], "application/x-ndjson")
    return model


def _anthropic(*ends: str) -> BaseChatModel:
    from langchain_anthropic import ChatAnthropic

    def body(end: str) -> bytes:
        # The usage opens this wire's stream, so it says nothing about the end.
        start = {"id": "msg", "type": "message", "role": "assistant", "content": [], "model": "m", "stop_reason": None,
                 "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 1}}
        rows: list[dict[str, Any]] = [
            {"type": "message_start", "message": start},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            *({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": w}} for w in _WORDS),
        ]
        if end == WHOLE:
            stop = {"stop_reason": "end_turn", "stop_sequence": None}
            rows += [{"type": "content_block_stop", "index": 0},
                     {"type": "message_delta", "delta": stop, "usage": {"output_tokens": 5}}, {"type": "message_stop"}]
        return _events(rows, named=True)

    model = ChatAnthropic(model="claude-sonnet-5-6", api_key="k", max_retries=0, max_tokens=100)
    model._async_client._client = _server([body(end) for end in ends])
    return model


def _gemini(*ends: str) -> BaseChatModel:
    from google.genai import types
    from langchain_google_genai import ChatGoogleGenerativeAI

    replies = iter(ends)
    # This wire reports the usage with every chunk, so it says nothing about the end.
    usage = types.GenerateContentResponseUsageMetadata(prompt_token_count=3, candidates_token_count=5)

    async def stream(**_kwargs: object) -> AsyncIterator[types.GenerateContentResponse]:
        end = next(replies)

        async def chunks() -> AsyncIterator[types.GenerateContentResponse]:
            for word in _WORDS:
                reason = types.FinishReason.STOP if end == WHOLE and word == _WORDS[-1] else None
                content = types.Content(role="model", parts=[types.Part(text=word)])
                candidate = types.Candidate(content=content, finish_reason=reason)
                yield types.GenerateContentResponse(candidates=[candidate], usage_metadata=usage)

        return chunks()

    model = ChatGoogleGenerativeAI(model="gemini-3.1-pro-preview", google_api_key="k")
    model.client.aio.models.generate_content_stream = stream
    return model


def _bedrock(*ends: str) -> BaseChatModel:
    from langchain_aws import ChatBedrockConverse

    replies = iter(ends)

    class _Runtime:
        def converse_stream(self, **_kwargs: object) -> dict[str, Any]:
            events: list[dict[str, Any]] = [{"messageStart": {"role": "assistant"}}]
            events += [{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": word}}} for word in _WORDS]
            if next(replies) == WHOLE:
                usage = {"inputTokens": 3, "outputTokens": 5, "totalTokens": 8}
                events += [{"contentBlockStop": {"contentBlockIndex": 0}}, {"messageStop": {"stopReason": "end_turn"}},
                           {"metadata": {"usage": usage, "metrics": {"latencyMs": 1}}}]
            return {"stream": iter(events)}

    return ChatBedrockConverse(
        model_id="anthropic.claude-sonnet-4-20250514-v1:0", client=_Runtime(), bedrock_client=object(),
        region_name="us-east-1", provider="anthropic",
    )


def _cohere(*ends: str) -> BaseChatModel:
    import cohere
    from langchain_cohere import ChatCohere

    def body(end: str) -> bytes:
        opened = {"role": "assistant", "content": [], "tool_plan": "", "tool_calls": [], "citations": []}
        rows: list[dict[str, Any]] = [
            {"type": "message-start", "id": "1", "delta": {"message": opened}},
            {"type": "content-start", "index": 0, "delta": {"message": {"content": {"type": "text", "text": ""}}}},
            *({"type": "content-delta", "index": 0, "delta": {"message": {"content": {"text": word}}}} for word in _WORDS),
        ]
        if end == WHOLE:
            tokens = {"input_tokens": 3, "output_tokens": 5}
            rows += [{"type": "content-end", "index": 0},
                     {"type": "message-end", "delta": {"finish_reason": "COMPLETE", "usage": {"billed_units": tokens, "tokens": tokens}}}]
        return _events(rows, named=True)

    model = ChatCohere(model="command-a-03-2025", cohere_api_key="k")
    model.async_client = cohere.AsyncClientV2(api_key="k", httpx_client=_server([body(end) for end in ends]))
    return model


async def _reply(transport: LangChainTransport) -> str:
    events = [event async for event in transport.stream([UserMessage(content="Why did the deploy fail?")])]
    assert isinstance(events[-1], StreamCompleteEvent)
    return events[-1].response.message.text


@pytest.mark.parametrize("model_name", ["", "a-model"], ids=["request names no model", "request names it"])
@pytest.mark.parametrize(
    "client", [_openai_responses, _groq, _mistral, _fireworks, _ollama, _anthropic, _gemini, _bedrock, _cohere],
)
async def test_a_reply_that_closed_halfway_is_not_a_whole_one(client: Callable[..., BaseChatModel], model_name: str) -> None:
    transport = LangChainTransport(client(WHOLE, CUT), model_name=model_name)
    assert await _reply(transport) == _TEXT
    with pytest.raises(TransportError) as raised:
        await _reply(transport)
    assert raised.value.code == "answer_cut_off"


@pytest.mark.parametrize("client", [_groq, _mistral, _fireworks])
async def test_a_reply_that_gives_its_usage_but_no_reason_is_whole(client: Callable[..., BaseChatModel]) -> None:
    """The usage comes last on these wires: the server finished and only left out the reason."""
    transport = LangChainTransport(client(WHOLE, USAGE_ONLY))
    for _ in range(2):
        assert await _reply(transport) == _TEXT


async def test_two_servers_with_a_model_of_the_same_name_are_two_endpoints() -> None:
    """One says why its replies end; the other, a compatible one that never does, sent a whole reply."""
    await _reply(LangChainTransport(_ollama(WHOLE, url="http://one.example"), model_name="llama3.3"))
    other = LangChainTransport(_ollama(CUT, url="http://two.example"), model_name="llama3.3")
    assert await _reply(other) == _TEXT
