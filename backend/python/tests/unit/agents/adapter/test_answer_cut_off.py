"""An answer whose stream closes halfway keeps what people have read and says that it was cut off (`answer_cut_off`).

The provider's connection closes in good order before the reply ended: nothing raises, the end is only missing.

Drives what a chat turn runs: a real `Agent` with the chat's retry wrapper, `LangChainTransport`, the answer streamer, the
transcript collector and `AnswerFinalizer`, over the real `ChatOpenAI` and the OpenAI SDK; only the wire is faked.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessageChunk
from langchain_openai import ChatOpenAI

from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.context import CancellationToken
from app.agent_loop_lib.core.exceptions import TransportError
from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.core.responses import StopReason
from app.agent_loop_lib.core.streaming import StreamCompleteEvent
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.core.usage_source import llm_usage_source
from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agent_loop_lib.transport.base import RetryConfig
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.agent_loop.answer_streamer import TerminalAnswerStreamer
from app.agents.agent_loop.error_classification import (
    classify_model_exception,
    run_error_text,
)
from app.agents.agent_loop.hooks import provider_failures
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.hooks.retry_with_status import retry_with_status
from app.agents.agent_loop.langchain_transport import LangChainTransport
from app.agents.agent_loop.respond import AnswerFinalizer
from harness_core.models.transports.base import llm_error_class
from tests.unit.agents.adapter.test_model_timeout_answers import _context, _Sink

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_URL = "http://models.example/v1"
_HALF = "The deploy failed because the migration"
_WHOLE = f"{_HALF} locked the table."


class _Wire:
    """An OpenAI-compatible server. Each reply is `(text, reason, usage)`: the reason it gives for the end, or None, and
    whether it reports usage. A reply without either is what a connection that closed halfway leaves."""

    def __init__(self, *replies: tuple[str, str | None, bool]) -> None:
        self._replies = list(replies)
        self.requests = 0

    def model(self, url: str = _URL, **kwargs: Any) -> ChatOpenAI:  # noqa: ANN401 - ChatOpenAI's own options
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        return ChatOpenAI(
            model="m", base_url=url, api_key="k", http_async_client=client, stream_usage=True, max_retries=0, **kwargs,
        )

    def _answer(self, _request: httpx.Request) -> httpx.Response:
        text, reason, usage = self._replies[min(self.requests, len(self._replies) - 1)]
        self.requests += 1
        rows: list[dict[str, Any]] = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": word}, "finish_reason": None}]}
            for word in text.splitlines(keepends=True) or [""]
        ]
        if reason:
            rows.append({"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]})
        if usage:
            rows.append({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 9, "total_tokens": 12}})
        frame = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m"}
        body = "".join(f"data: {json.dumps({**frame, **row})}\n\n" for row in rows)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


class _Replies:
    """A LangChain chat model. Its first reply is a whole one that says why it ended; then come the given ones, each a
    list of chunks."""

    def __init__(self, *replies: list[AIMessageChunk]) -> None:
        self._replies = iter([
            [AIMessageChunk(content=_WHOLE, response_metadata={"finish_reason": "stop"})], *replies,
        ])

    def bind_tools(self, tools: list[object], **kwargs: object) -> _Replies:
        return self

    async def astream(self, messages: list, config: object = None, **kwargs: object) -> AsyncIterator[AIMessageChunk]:
        for chunk in next(self._replies):
            yield chunk


@dataclass
class _Turn:
    success: bool
    output: str | None
    completion: dict[str, Any]


async def _turn(model: object, mode: str | None = None, source: str | None = None) -> _Turn:
    context = _context(mode)
    transports = TransportRegistry()
    transports.register("langchain", lambda: LangChainTransport(model, model_name="m"))
    runtime = AgentRuntime(
        transport_registry=transports, tool_registry=ToolRegistry(), event_emitter=context.transcript_collector,
    )
    runtime.hooks.wrapper(HookEvent.PRE_MODEL_CALL).use(retry_with_status(_Sink(), RetryConfig(
        initial_delay=0.0, backoff_factor=1.0, max_delay=0.0,
    )))
    agent = Agent(AgentSpec(
        name="pipeshub-agent", system_prompt="Answer.",
        model=ModelSpec(provider="langchain", model="m"), loop=ReActLoop(), max_turns=2,
    ), runtime)
    collector = CitationCollector(context)
    streamer = TerminalAnswerStreamer(context, collector, _Sink())
    streamer._emit_interval = 0.0
    with llm_usage_source(source or "main"):
        async for event in agent.stream(Goal(description="Why did the deploy fail?")):
            await streamer.on_event(event)
    result = agent.last_stream_result
    completion = await AnswerFinalizer(context, collector).run(
        agent_success=result.success, agent_error=run_error_text(result), agent_error_code=result.error_code,
        agent_output=result.output, event_sink=_Sink(), streamed_answer=streamer.streamed_answer,
        cut_off_answer=streamer.cut_off_answer,
    )
    return _Turn(result.success, result.output, completion)


def _keeps_its_text(turn: _Turn, text: str, code: str = "answer_cut_off") -> None:
    assert turn.success is False
    assert (turn.completion["errorCode"], turn.completion["answerMatchType"]) == (code, "Error")
    assert turn.completion["answer"].strip() == text
    # Saved as the answer's text, so a reload shows what people have read.
    assert [p["content"].strip() for p in turn.completion["parts"] if p["type"] == "text"] == [text]


class TestAStreamThatClosesBeforeTheReplyEnded:
    @pytest.mark.parametrize(("mode", "code"), [(None, "answer_cut_off"), ("cpu", "answer_cut_off_cpu")])
    async def test_the_answer_keeps_its_text_and_says_it_was_cut_off(self, mode: str | None, code: str) -> None:
        wire = _Wire((_WHOLE, "stop", True), (_HALF, None, False))
        assert (await _turn(wire.model())).output == _WHOLE

        cut = await _turn(wire.model(), mode)

        _keeps_its_text(cut, _HALF, code)
        # Not written a second time: the text stays on the page, and trying again is the person's choice.
        assert wire.requests == 2

    async def test_a_server_that_never_says_why_a_reply_ended_is_never_called_cut_off(self) -> None:
        wire = _Wire((_WHOLE, None, False))
        for _ in range(3):
            assert (await _turn(wire.model())).output == _WHOLE

    async def test_a_server_that_reports_the_usage_but_no_reason_finished_its_reply(self) -> None:
        wire = _Wire((_WHOLE, "stop", True), (_WHOLE, None, True))
        for _ in range(2):
            assert (await _turn(wire.model())).output == _WHOLE

    async def test_an_answer_with_its_last_line_is_whole_whatever_the_server_says(self) -> None:
        """The prompt asks for the confidence last, so it is there only when nothing is missing: a server that stops
        giving reasons, or a gateway that sends some replies elsewhere, does not turn whole answers into cut ones."""
        wire = _Wire((_WHOLE, "stop", False), (f"{_WHOLE}\n\n---\nConfidence: High", None, False))
        for _ in range(2):
            turn = await _turn(wire.model())
            assert (turn.success, turn.completion["answer"].strip()) == (True, _WHOLE)

    async def test_what_one_server_does_says_nothing_about_another(self) -> None:
        await _turn(_Wire((_WHOLE, "stop", True)).model())
        other = _Wire((_WHOLE, None, False)).model("http://gateway.example/v1")
        assert (await _turn(other)).output == _WHOLE

    async def test_a_sub_agents_reply_is_asked_for_again(self) -> None:
        """Nobody waits at its Try again, and half of it would reach the parent agent as the whole."""
        wire = _Wire((_WHOLE, "stop", True), (_HALF, None, False), (_WHOLE, "stop", True))
        await _turn(wire.model())

        turn = await _turn(wire.model(), source="sub_agent:research")

        assert (turn.success, turn.output, wire.requests) == (True, _WHOLE, 3)

    @pytest.mark.parametrize(("text", "tool_choice"), [
        # The agent asks again by itself for a reply that only announces work.
        ("Let me search for that.", None),
        # The last answer of a run past its limit says so already; failing it would replace it with a fixed sentence.
        (_HALF, "none"),
        # Nothing to keep: an empty reply is asked for again.
        ("\n", None),
    ])
    async def test_a_reply_the_agent_takes_care_of_is_left_to_it(self, text: str, tool_choice: str | None) -> None:
        wire = _Wire((_WHOLE, "stop", True), (text, None, False))
        transport = LangChainTransport(wire.model(), model_name="m")
        for expected in (_WHOLE, text):
            events = [e async for e in transport.stream([UserMessage(content="q")], tool_choice=tool_choice)]
            assert isinstance(events[-1], StreamCompleteEvent)
            assert events[-1].response.message.text == expected

    async def test_a_reply_with_a_tool_call_may_come_without_a_reason(self) -> None:
        call = AIMessageChunk(
            content="Looking.", tool_call_chunks=[{"name": "lookup", "args": '{"q": "x"}', "id": "c1", "index": 0}],
        )
        transport = LangChainTransport(_Replies([call]), model_name="m")
        for _ in range(2):
            events = [e async for e in transport.stream([UserMessage(content="q")])]
        assert [c.name for c in events[-1].response.message.tool_calls] == ["lookup"]

    async def test_an_answer_the_person_stopped_was_not_cut_off(self) -> None:
        token = CancellationToken()
        model = _Replies([AIMessageChunk(content=_HALF), AIMessageChunk(content=" locked")])
        transport = LangChainTransport(model, model_name="m", cancellation_token=token)
        _ = [e async for e in transport.stream([UserMessage(content="q")])]
        events = []
        async for event in transport.stream([UserMessage(content="q")]):
            events.append(event)
            token.cancel()
        assert (events[-1].response.stop_reason, events[-1].response.message.text) == (StopReason.CANCELLED, _HALF)

    async def test_a_long_answer_keeps_the_part_before_its_output_limit_too(self) -> None:
        """A reply that reached the output limit goes on in a second call: people have read both parts."""
        wire = _Wire((_HALF, "length", True), (" locked", None, False))
        _keeps_its_text(await _turn(wire.model()), f"{_HALF} locked")

    @pytest.mark.parametrize("nothing", ["---", "**", "::artifact[a.pdf](https://files.example/a){pdf}"])
    async def test_our_own_words_are_not_saved_as_text_that_was_cut_off(self, nothing: str) -> None:
        """Nothing readable was shown, so there is nothing to keep: it is a failed answer like any other."""
        turn = await _turn(_Wire((_WHOLE, "stop", True), (nothing, None, False)).model())
        assert turn.completion["answer"] == _WHOLE
        cut = await _turn(_Wire((nothing, None, False)).model())
        assert (cut.success, cut.completion["errorCode"]) == (False, "unknown")
        assert "Please try again" in cut.completion["answer"]

    async def test_admins_are_not_told_that_the_provider_keeps_failing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """It was reached and it answered: its key and its status are not what an admin has to check."""
        told = AsyncMock(return_value=True)
        monkeypatch.setattr(provider_failures, "tell_admins", told)
        transport = LangChainTransport(_Wire((_WHOLE, "stop", True), (_HALF, None, False)).model(), model_name="m")
        watched = provider_failures.provider_failures("org-cut-off", "openAI", object())

        async def ask() -> None:
            _ = [e async for e in transport.stream([UserMessage(content="q")])]

        await watched(ask)
        for _ in range(provider_failures.FAILURES_BEFORE_NOTICE + 1):
            with pytest.raises(TransportError):
                await watched(ask)
        told.assert_not_called()

    async def test_it_is_classed_as_the_dropped_connection_it_is(self) -> None:
        """A warning, not an alert about our code; and a durable run, which reads the class, sends the call again."""
        wire = _Wire((_WHOLE, "stop", True), (_HALF, None, False))
        transport = LangChainTransport(wire.model(), model_name="m")
        _ = [e async for e in transport.stream([UserMessage(content="q")])]
        with pytest.raises(TransportError) as raised:
            _ = [e async for e in transport.stream([UserMessage(content="q")])]

        assert (raised.value.code, raised.value.partial_output) == ("answer_cut_off", True)
        assert llm_error_class(raised.value) == "unavailable"
        assert classify_model_exception(raised.value) == "server_error"
        assert _HALF not in str(raised.value)
