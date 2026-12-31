"""A direct transport tells a reply whose stream closed halfway from a whole one (`reply_end`).

Each transport reads its own wire through its own SDK or HTTP client, with only the connection faked: the whole reply says
why it ended in that wire's words, and the cut one is the same reply up to where the connection closed, in good order.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from harness_core.kernel.core.exceptions import TransportError
from harness_core.kernel.core.messages import AssistantMessage, ToolCall, UserMessage
from harness_core.kernel.core.streaming import StreamCompleteEvent, TextDeltaEvent
from harness_core.models.sigv4 import AwsCredentials
from harness_core.models.transports.reply_end import ReplyEnds, check_reply_end
from harness_core.testing.cloud_providers import converse_stream

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from harness_core.models.transports.base import LLMTransport

_WORDS = ("The deploy failed ", "because")
_URL = "http://models.example"


def _sse(rows: list[dict[str, Any]], *, named: bool = False) -> bytes:
    return "".join(
        (f"event: {row['type']}\n" if named else "") + f"data: {json.dumps(row)}\n\n" for row in rows
    ).encode()


def _http(body: bytes, kind: str = "text/event-stream") -> httpx.AsyncClient:
    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": kind}, content=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url=_URL)


def _chat(*, whole: bool) -> LLMTransport:
    from harness_core.models.transports.openai import OpenAITransport

    rows = [{"choices": [{"index": 0, "delta": {"content": word}, "finish_reason": None}]} for word in _WORDS]
    if whole:
        rows.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    frame = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    body = _sse([{**frame, **row} for row in rows])
    return OpenAITransport(api_key="k", model="m", base_url=f"{_URL}/v1", http_client=_http(body), max_retries=0)


def _responses(*, whole: bool) -> LLMTransport:
    from harness_core.models.transports.openai import OpenAITransport, RequestDefaults

    rows: list[dict[str, Any]] = [{"type": "response.output_text.delta", "output_index": 0, "delta": w} for w in _WORDS]
    if whole:
        text = {"type": "output_text", "text": "".join(_WORDS), "annotations": []}
        message = {"id": "msg", "type": "message", "role": "assistant", "status": "completed", "content": [text]}
        rows.append({"type": "response.completed", "response": {
            "id": "resp", "object": "response", "created_at": 1, "model": "m", "status": "completed", "output": [message],
            "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
        }})
    return OpenAITransport(
        api_key="k", model="m", base_url=f"{_URL}/v1", http_client=_http(_sse(rows, named=True)), max_retries=0,
        defaults=RequestDefaults(use_responses_api=True, model="m"),
    )


def _anthropic(*, whole: bool) -> LLMTransport:
    from harness_core.models.transports.anthropic import AnthropicTransport

    # The usage opens this wire's stream, so it says nothing about the end.
    start = {"id": "msg", "type": "message", "role": "assistant", "content": [], "model": "m", "stop_reason": None,
             "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 1}}
    rows: list[dict[str, Any]] = [
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        *({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": word}} for word in _WORDS),
    ]
    if whole:
        rows += [
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 4}},
            {"type": "message_stop"},
        ]
    return AnthropicTransport(api_key="k", model="m", http_client=_http(_sse(rows, named=True)), max_retries=0)


def _gemini(*, whole: bool) -> LLMTransport:
    from google.genai import types

    from harness_core.models.transports.gemini import GeminiTransport

    transport = GeminiTransport(api_key="k", model="m")

    async def stream(**_kwargs: object) -> AsyncIterator[types.GenerateContentResponse]:
        async def chunks() -> AsyncIterator[types.GenerateContentResponse]:
            for word in _WORDS:
                ends = types.FinishReason.STOP if whole and word == _WORDS[-1] else None
                content = types.Content(role="model", parts=[types.Part(text=word)])
                yield types.GenerateContentResponse(candidates=[types.Candidate(content=content, finish_reason=ends)])
            # The reason may come before the last chunk.
            yield types.GenerateContentResponse(
                usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=3, candidates_token_count=4),
            )

        return chunks()

    transport._client.aio.models.generate_content_stream = stream
    return transport


def _bedrock(*, whole: bool) -> LLMTransport:
    from harness_core.models.transports.bedrock_converse import BedrockConverseTransport

    events: list[tuple[str, dict[str, Any]]] = [
        ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": word}}) for word in _WORDS
    ]
    if whole:
        events.append(("messageStop", {"stopReason": "end_turn"}))
    http = _http(converse_stream(tuple(events)), "application/vnd.amazon.eventstream")
    return BedrockConverseTransport(region="us-east-1", credentials=AwsCredentials("id", "key"), model="m", base_url=_URL, http=http)


def _ollama(*, whole: bool) -> LLMTransport:
    from harness_core.models.transports.ollama import OllamaTransport

    rows: list[dict[str, Any]] = [{"message": {"content": word}, "done": False} for word in _WORDS]
    if whole:
        rows.append({"message": {"content": ""}, "done": True})  # an older server gives no `done_reason`
    transport = OllamaTransport(base_url=_URL, model="m")
    transport._client = _http(b"".join(json.dumps(row).encode() + b"\n" for row in rows), "application/x-ndjson")
    return transport


async def _streamed(transport: LLMTransport, shown: list[str]) -> StreamCompleteEvent:
    last: object = None
    async for last in transport.stream([UserMessage(content="Why did the deploy fail?")]):
        if isinstance(last, TextDeltaEvent):
            shown.append(last.delta)
    assert isinstance(last, StreamCompleteEvent)
    return last


@pytest.mark.parametrize("wire", [_chat, _responses, _anthropic, _gemini, _bedrock, _ollama])
async def test_a_stream_that_closed_halfway_is_not_a_whole_reply(wire: Callable[..., LLMTransport]) -> None:
    # This endpoint has not said yet why any reply of its ended, so the missing reason means nothing.
    await _streamed(wire(whole=False), [])
    assert (await _streamed(wire(whole=True), [])).response.message.text == "".join(_WORDS)

    shown: list[str] = []
    with pytest.raises(TransportError) as raised:
        await _streamed(wire(whole=False), shown)

    assert "".join(shown) == "".join(_WORDS)  # pieces that came together may be joined
    assert (raised.value.code, raised.value.partial_output, raised.value.retryable) == ("answer_cut_off", True, False)


async def test_how_one_route_of_a_server_ends_its_replies_says_nothing_of_another() -> None:
    await _streamed(_responses(whole=True), [])
    assert (await _streamed(_chat(whole=False), [])).response.message.text == "".join(_WORDS)


async def test_a_chat_server_that_sent_the_usage_finished_its_reply() -> None:
    from harness_core.models.transports.openai import OpenAITransport

    await _streamed(_chat(whole=True), [])
    rows = [
        {"choices": [{"index": 0, "delta": {"content": "Yes."}, "finish_reason": None}]},
        {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}},
    ]
    transport = OpenAITransport(api_key="k", model="m", base_url=f"{_URL}/v1", http_client=_http(_sse(rows)), max_retries=0)
    assert (await _streamed(transport, [])).response.message.text == "Yes."


class TestWhatIsLeftAlone:
    """Each of these comes from an endpoint known to say why its replies end."""

    @staticmethod
    def _check(message: AssistantMessage, **kwargs: Any) -> None:  # noqa: ANN401 - check_reply_end's own keywords
        text = AssistantMessage(content="Because of the migration.")  # pyright: ignore[reportArgumentType]
        check_reply_end("test", text, model="m", address=_URL, ended=True)
        check_reply_end("test", message, **{"model": "m", "address": _URL, "ended": False, **kwargs})

    def test_a_cut_reply_raises(self) -> None:
        with pytest.raises(TransportError):
            self._check(AssistantMessage(content="Because"))  # pyright: ignore[reportArgumentType]

    @pytest.mark.parametrize(("message", "kwargs"), [
        (AssistantMessage(content="Looking.", tool_calls=[ToolCall(id="c", name="lookup")]), {}),
        (AssistantMessage(content="\n"), {}),
        (AssistantMessage(content="Because"), {"tool_choice": "none"}),
        (AssistantMessage(content="Because"), {"model": "other"}),
        (AssistantMessage(content="Because"), {"address": "http://other.example"}),
        (AssistantMessage(content="Because"), {"model": ""}),
    ], ids=["tool call", "no text", "answer-only turn", "another model", "another address", "unnamed model"])
    def test_it_does_not(self, message: AssistantMessage, kwargs: dict[str, Any]) -> None:
        self._check(message, **kwargs)

    @pytest.mark.parametrize("other", [
        AssistantMessage(content="Looking.", tool_calls=[ToolCall(id="c", name="lookup")]),
        AssistantMessage(content=""),
    ], ids=["tool call", "no text"])
    def test_only_a_text_reply_teaches_how_text_replies_end(self, other: AssistantMessage) -> None:
        """A server that says why only when it calls a tool is never accused over its text replies."""
        check_reply_end("test", other, model="m", address=_URL, ended=True)
        check_reply_end("test", AssistantMessage(content="Because"), model="m", address=_URL, ended=False)

    def test_a_reply_without_its_end_teaches_nothing(self) -> None:
        ends = ReplyEnds()
        assert [ends.cut_off("m", _URL, ended=False) for _ in range(3)] == [False] * 3
        assert ends.cut_off("m", _URL, ended=True) is False
        assert ends.cut_off("m", _URL, ended=False) is True
