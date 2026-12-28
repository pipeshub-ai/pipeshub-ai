"""``join_texts``: a model's words that arrive together reach its SDK as one event, and nothing else a provider sends changes."""

from __future__ import annotations

import json
import random
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_openai import ChatOpenAI
from openai import AsyncOpenAI
from openai.lib.streaming.chat import ChatCompletionStreamState

from app.agents.agent_loop import langchain_transport
from app.agents.agent_loop.langchain_transport import LangChainTransport
from harness_core.kernel.core.messages import UserMessage
from harness_core.kernel.core.streaming import _joined as as_pieces
from harness_core.kernel.core.tool_schema import ToolSchema
from harness_core.models.transports import connections, joined_texts
from harness_core.models.transports.joined_texts import join_texts
from tests.support.cpu_budget import thread_cpu

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_TOOL = ToolSchema(name="lookup", description="Look up.", input_schema={"type": "object", "properties": {}})


def _chunk(delta: dict[str, Any] | None = None, finish: str | None = None, **more: object) -> dict[str, Any]:
    choices = [] if delta is None else [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}]
    return {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-x", "choices": choices, **more}


def _call(arguments: str, **opener: object) -> dict[str, Any]:
    function = {"arguments": arguments, **({"name": opener.pop("name")} if opener else {})}
    return {"tool_calls": [{"index": 0, **opener, "function": function}]}


def _wire(events: list[dict[str, Any]], done: bytes = b"data: [DONE]\n\n") -> bytes:
    named = [b"event: " + e["type"].encode() + b"\n" if "type" in e else b"" for e in events]
    return b"".join(name + b"data: " + json.dumps(e).encode() + b"\n\n" for name, e in zip(named, events, strict=True)) + done


class _Blocks(httpx.AsyncByteStream):
    """A body that arrives in these blocks, and may then break off."""

    def __init__(self, *blocks: bytes, failure: Exception | None = None) -> None:
        self._blocks, self._failure = blocks, failure

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for block in self._blocks:
            yield block
        if self._failure:
            raise self._failure


def _client(respond: Callable[[], httpx.Response]) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: respond()))
    join_texts(client)
    join_texts(client)
    assert len(client.event_hooks["response"]) == 1
    return client


async def _blocks_read(*blocks: bytes, headers: dict[str, str] | None = None) -> list[bytes]:
    headers = {"content-type": "text/event-stream; charset=utf-8", **(headers or {})}
    async with _client(lambda: httpx.Response(200, headers=headers, stream=_Blocks(*blocks))) as client:
        return [block async for block in (await client.send(client.build_request("GET", "http://llm.test"), stream=True)).aiter_raw()]


async def _read(*blocks: bytes, headers: dict[str, str] | None = None) -> bytes:
    return b"".join(await _blocks_read(*blocks, headers=headers))


TEXT = [
    _chunk({"role": "assistant", "content": ""}), _chunk({"reasoning_content": "Let "}), _chunk({"reasoning_content": "me see."}),
    _chunk({"content": "Hel"}, obfuscation="aX"), _chunk({"content": 'lo "you" '}, obfuscation="b"), _chunk({"content": "\n\n\u00e9\U0001f600"}),
    _chunk({}, "stop"), _chunk(usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}),
]
CALL = [
    _chunk(_call("", id="t1", type="function", name="lookup")), _chunk(_call('{"q": ')), _chunk(_call('"x"}')),
    _chunk({}, "tool_calls"), _chunk(usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}),
]


async def test_neighbours_that_differ_in_nothing_but_the_text_they_add_become_one() -> None:
    odd = [
        _chunk({"content": "a"}), _chunk({"content": "b"}, "stop"), _chunk({"content": "c"}), _chunk({"content": "d"}, usage={"total_tokens": 1}),
        {**_chunk({"content": "e"}), "id": "c2"}, {**_chunk({"content": "f"}), "choices": [{"index": 1, "delta": {"content": "f"}}]},
        _chunk({"content": "g", "reasoning_content": "h"}), _chunk({"content": "i", "reasoning_content": "h"}), _chunk({"content": ""}), _chunk({"content": ""}),
        *[_chunk({"content": "ha", **_call("1")})] * 2, *[_chunk({"content": ["l"]})] * 2, *[_chunk(_call(""))] * 2,
        *[{"choices": [{"index": 0, "delta": {"content": "ha"}, "logprobs": {"content": [{"token": "ha"}]}}]}] * 2,
        *[{"choices": [{"index": 0, "delta": {"tool_calls": [{"index": i, "function": {"arguments": "1"}} for i in (0, 1)]}}]}] * 2,
    ]
    word = _wire([_chunk({"content": "k"})], b"")
    comment, broken, named = b": still there\n\n", b"data: {no json\n\n", b"event: a\n" + word + b"event: b\n" + word
    wire = _wire(TEXT + CALL, b"") + comment + _wire(odd, b"") + broken + named + _wire([])
    joined = _wire([
        TEXT[0], _chunk({"reasoning_content": "Let me see."}), _chunk({"content": 'Hello "you" \n\n\u00e9\U0001f600'}, obfuscation="aX"), *TEXT[6:],
        CALL[0], _chunk(_call('{"q": "x"}')), *CALL[3:],
    ], b"") + comment + _wire(odd, b"") + broken + named + _wire([])

    def told(body: bytes) -> list[object]:
        return [json.loads(e[6:]) if e.startswith(b"data: {\"") else e for e in body.split(b"\n\n")]

    assert told(await _read(wire)) == told(joined)


@pytest.mark.parametrize("seed", range(20))
async def test_the_sdk_builds_the_same_answer_however_the_stream_is_cut(seed: int) -> None:
    rnd = random.Random(seed)
    events = [*TEXT[:-2], *CALL]
    for _ in range(30):
        events.insert(rnd.randrange(3, 6), _chunk({"content": rnd.choice(["word ", "\u00e9", "\n\n", "data: ", "\\", '"'])}))
    wire = _wire(events)
    cuts = sorted(rnd.sample(range(1, len(wire)), rnd.choice([0, 1, 5, 60])))
    blocks = [wire[a:b] for a, b in zip([0, *cuts], [*cuts, len(wire)], strict=True)]

    async def answer(client: httpx.AsyncClient) -> tuple[dict[str, Any], int]:
        state, count = ChatCompletionStreamState(), 0
        sdk = AsyncOpenAI(api_key="k", base_url="http://llm.test/v1", http_client=client)
        async for chunk in await sdk.chat.completions.create(model="m", messages=[], stream=True):
            state.handle_chunk(chunk)
            count += 1
        return state.current_completion_snapshot.model_dump(), count

    def respond() -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Blocks(*blocks))

    theirs, sent = await answer(httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: respond())))
    ours, read = await answer(_client(respond))
    assert ours == theirs
    assert sent == len(events)
    assert read < sent or len(cuts) == 60


async def test_an_event_is_passed_on_as_soon_as_it_is_whole() -> None:
    one, two, three, four = (_wire([_chunk({"content": word})], b"") for word in ("one", "two", "three", "four"))
    blocks = _Blocks(one + two[:30], two[30:-1], b"", two[-1:], three + four, failure=httpx.ReadError("gone"))
    got: list[bytes] = []
    async with _client(lambda: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=blocks)) as client:
        with pytest.raises(httpx.ReadError, match="gone"):
            async for block in (await client.send(client.build_request("GET", "http://llm.test"), stream=True)).aiter_raw():
                got.append(block)  # noqa: PERF401 - a comprehension would lose what came before the failure
    assert [json.loads(block[6:])["choices"][0]["delta"]["content"] for block in got] == ["one", "two", "threefour"]


async def test_what_is_no_plain_event_stream_stays_as_it_is() -> None:
    wire = _wire(TEXT)
    with_cr = wire.replace(b"\n", b"\r\n")
    assert await _blocks_read(with_cr[:500], with_cr[500:]) == [with_cr[:500], with_cr[500:]], "nor later"
    assert await _read(wire, headers={"content-encoding": "br"}) == wire
    assert await _read(wire, headers={"content-type": "application/json"}) == wire
    assert await _read(wire[:-1]) != b"", "an end without its blank line is not lost"
    assert (await _read(wire[:-1])).endswith(b"data: [DONE]\n")
    join_texts(object())


async def test_an_event_of_many_megabytes_is_searched_once() -> None:
    event = b"data: " + b"A" * 20_000_000 + b"\n\n"
    with thread_cpu() as work:
        assert await _read(*(event[at : at + 16_384] for at in range(0, len(event), 16_384))) == event
    assert work.seconds < 1, "with a search from its start for every block it takes several seconds"


def _responses() -> list[dict[str, Any]]:
    def text(words: str, number: int) -> dict[str, Any]:
        return {"type": "response.output_text.delta", "item_id": "m1", "output_index": 0, "content_index": 0, "delta": words, "sequence_number": number}

    done = {"id": "r1", "object": "response", "created_at": 1, "model": "gpt-x", "status": "completed", "error": None, "tools": [],
            "parallel_tool_calls": True, "tool_choice": "auto", "metadata": {}, "instructions": None, "incomplete_details": None,
            "output": [{"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "Hello you", "annotations": []}]}],
            "usage": {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13,
                      "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}
    return [
        {"type": "response.created", "response": {**done, "status": "in_progress", "output": [], "usage": None}, "sequence_number": 0},
        text("Hel", 1), text("lo ", 2), text("you", 3), {"type": "response.completed", "response": done, "sequence_number": 4},
    ]


def _anthropic() -> list[dict[str, Any]]:
    def delta(index: int, kind: str, key: str, words: str) -> dict[str, Any]:
        return {"type": "content_block_delta", "index": index, "delta": {"type": kind, key: words}}

    return [
        {"type": "message_start", "message": {"id": "m1", "type": "message", "role": "assistant", "content": [], "model": "claude-x",
                                              "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 9, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        delta(0, "text_delta", "text", "Hel"), delta(0, "text_delta", "text", "lo "), {"type": "ping"}, delta(0, "text_delta", "text", "you"),
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "t1", "name": "lookup", "input": {}}},
        delta(1, "input_json_delta", "partial_json", '{"q": '), delta(1, "input_json_delta", "partial_json", '"x"}'),
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 4}},
        {"type": "message_stop"},
    ]


def _openai_model(client: httpx.AsyncClient, *, responses: bool = False) -> ChatOpenAI:
    return ChatOpenAI(model="gpt-x", api_key="k", base_url="http://llm.test/v1", http_async_client=client, use_responses_api=responses, stream_usage=True)


def _anthropic_model(client: httpx.AsyncClient) -> ChatAnthropic:
    model = ChatAnthropic(model="claude-x", api_key="k", max_tokens=100)
    model._async_client._client = client
    return model


@pytest.mark.parametrize(("events", "model", "fewer"), [
    (TEXT, _openai_model, 2), (CALL, _openai_model, 1), (_responses(), lambda c: _openai_model(c, responses=True), 2), (_anthropic(), _anthropic_model, 2),
], ids=["text", "a call", "responses", "anthropic"])
async def test_through_langchain_the_model_says_the_same_in_fewer_events(
    events: list[dict[str, Any]], model: Callable[[httpx.AsyncClient], Any], fewer: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _wire(events, b"" if events[-1].get("type") == "message_stop" else b"data: [DONE]\n\n")
    said = []
    for join in (join_texts, lambda _client: None):
        monkeypatch.setattr(langchain_transport, "join_texts", join)
        answer = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Blocks(body))
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request, answer=answer: answer))
        said.append([event async for event in LangChainTransport(model(client)).stream([UserMessage(content="hi")], [_TOOL])])
    ours, theirs = said
    assert [e.model_dump() for e in as_pieces(ours)] == [e.model_dump() for e in as_pieces(theirs)]
    assert len(ours) == len(theirs) - fewer


@pytest.mark.parametrize("model", [_openai_model, _anthropic_model])
async def test_a_langchain_model_gets_the_joining_and_the_connection_that_waits_for_neighbours(model: Callable[[httpx.AsyncClient], Any]) -> None:
    client = httpx.AsyncClient()
    LangChainTransport(model(client))
    assert client.event_hooks["response"] == [joined_texts._read_joined]
    assert isinstance(client._transport._pool._network_backend, connections._Backend)
