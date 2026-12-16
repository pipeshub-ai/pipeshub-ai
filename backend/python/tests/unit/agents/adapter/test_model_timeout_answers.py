"""A chat turn whose model call ran out of time, found every slot of the local model busy, or never reached the
model's server answers with a code of its own (`model_failure_answer`), and the answer is saved with it.

Drives the pieces `stream_bridge.py` wires for a chat request: a real `Agent` with the PipesHub retry wrapper,
`LangChainTransport` over a LangChain chat model that fails the way the OpenAI SDK does, `TerminalAnswerStreamer`,
the transcript collector, and `AnswerFinalizer` with the run's error text and code.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import openai
import pytest
from langchain_core.messages import AIMessageChunk

from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agent_loop_lib.transport.base import RetryConfig
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.agent_loop.answer_streamer import TerminalAnswerStreamer
from app.agents.agent_loop.error_classification import run_error_text
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.hooks.retry_with_status import retry_with_status
from app.agents.agent_loop.langchain_transport import LangChainTransport
from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from app.agents.chat_modes.private_mode import ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.local_wire import ModelSlotsBusy
from app.ai_mode.resolver import ResolvedMode
from tests.unit.agents.adapter.conftest import make_context

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from app.agents.agent_loop.context import AgentContext

_REQUEST = httpx.Request("POST", "http://llm.internal:8080/v1/chat/completions")
_PARTIAL = ["The deploy failed because ", "the migration "]


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def write(self, event: dict) -> bool:
        self.events.append(event)
        return True


def _timed_out() -> Exception:
    return openai.APITimeoutError(request=_REQUEST)


def _busy() -> Exception:
    try:
        raise ModelSlotsBusy("no model slot freed in time")
    except ModelSlotsBusy as busy:
        try:
            raise openai.APITimeoutError(request=_REQUEST) from busy
        except openai.APITimeoutError as exc:
            return exc


def _unreachable() -> Exception:
    try:
        raise httpx.ConnectError("All connection attempts failed")
    except httpx.ConnectError as refused:
        try:
            raise openai.APIConnectionError(request=_REQUEST) from refused
        except openai.APIConnectionError as exc:
            return exc


def _stalled() -> Exception:
    # What the local wire's stream raises when the answer stops coming before the call's deadline.
    return httpx.ReadTimeout("the model call ran past its time limit")


class _FailingModel:
    """A LangChain chat model whose every stream sends `chunks` and then fails with `error()`."""

    def __init__(self, chunks: list[str], error: Callable[[], Exception]) -> None:
        self._chunks = chunks
        self._error = error
        self.attempts = 0

    def bind_tools(self, tools: list[object], **kwargs: object) -> _FailingModel:
        return self

    async def astream(self, messages: list, config: object = None, **kwargs: object) -> AsyncIterator[AIMessageChunk]:
        self.attempts += 1
        for text in self._chunks:
            yield AIMessageChunk(content=text)
        raise self._error()


def _context(mode: str | None) -> AgentContext:
    context = make_context(protocol="agui", transcript_collector=TranscriptCollector())
    if mode is not None:
        contract = load_contract()
        context.tool_state[PROFILE_STATE_KEY] = ChatProfile(
            ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {}),
            STARTING_BUDGETS[mode],
        )
    return context


async def _turn(model: _FailingModel, mode: str | None = None) -> dict[str, Any]:
    context = _context(mode)
    transports = TransportRegistry()
    transports.register("langchain", lambda: LangChainTransport(model))
    runtime = AgentRuntime(
        transport_registry=transports, tool_registry=ToolRegistry(), event_emitter=context.transcript_collector,
    )
    runtime.hooks.wrapper(HookEvent.PRE_MODEL_CALL).use(retry_with_status(_Sink(), RetryConfig(
        initial_delay=0.0, backoff_factor=1.0, max_delay=0.0,
    )))
    agent = Agent(AgentSpec(
        name="pipeshub-agent", system_prompt="Answer.",
        model=ModelSpec(provider="langchain", model="gemma"), loop=ReActLoop(), max_turns=2,
    ), runtime)
    sink = _Sink()
    collector = CitationCollector(context)
    streamer = TerminalAnswerStreamer(context, collector, sink)
    streamer._emit_interval = 0.0
    async for event in agent.stream(Goal(description="Why did the deploy fail?")):
        await streamer.on_event(event)
    result = agent.last_stream_result
    assert result.success is False
    return await AnswerFinalizer(context, collector).run(
        agent_success=result.success, agent_error=run_error_text(result), agent_error_code=result.error_code,
        agent_output=result.output, event_sink=sink, streamed_answer=streamer.streamed_answer,
        cut_off_answer=streamer.cut_off_answer,
    )


def _no_raw_text(completion: dict[str, Any]) -> None:
    for leak in ("Error", "Timeout", "http://", "llm.internal", "Traceback", "Request timed out"):
        assert leak not in completion["answer"]


@pytest.mark.parametrize(("mode", "code"), [(None, "model_timeout"), ("cpu", "model_timeout_cpu"),
                                            ("gpu_small", "model_timeout")])
async def test_a_model_that_did_not_start_answering_in_time(mode: str | None, code: str) -> None:
    completion = await _turn(_FailingModel([], _timed_out), mode)

    assert completion["errorCode"] == code
    assert completion["answerMatchType"] == "Error"
    assert ("GPU" in completion["answer"]) is (mode == "cpu")
    assert "took too long to start answering" in completion["answer"]
    assert completion["parts"][-1]["content"] == completion["answer"]
    _no_raw_text(completion)


@pytest.mark.parametrize(("mode", "code"), [(None, "model_timeout"), ("cpu", "model_timeout_cpu")])
@pytest.mark.parametrize("shown", [["---"], ["\n\n", "***"]])
async def test_a_stall_after_nothing_readable_is_a_timeout_not_an_empty_answer(
    mode: str | None, code: str, shown: list[str],
) -> None:
    completion = await _turn(_FailingModel(shown, _stalled), mode)

    assert completion["errorCode"] == code
    assert "took too long to start answering" in completion["answer"]
    _no_raw_text(completion)


@pytest.mark.parametrize(("mode", "code"), [(None, "answer_cut_off"), ("cpu", "answer_cut_off_cpu")])
async def test_a_model_that_stalled_mid_answer_keeps_what_it_had_shown(mode: str | None, code: str) -> None:
    model = _FailingModel(_PARTIAL, _stalled)

    completion = await _turn(model, mode)

    assert model.attempts > 1  # the retry wrapper tried again, and the last attempt's text is what stays
    assert completion["errorCode"] == code
    assert completion["answer"].strip() == "".join(_PARTIAL).strip()
    # Saved as the answer's text, so a reload shows the same partial answer the code's notice is drawn under.
    assert [p["content"] for p in completion["parts"] if p["type"] == "text"] == [completion["answer"]]


@pytest.mark.parametrize(("mode", "code"), [("cpu", "model_busy_cpu"), ("gpu_large", "model_busy")])
async def test_every_slot_busy_says_the_model_was_busy(mode: str, code: str) -> None:
    completion = await _turn(_FailingModel([], _busy), mode)

    assert completion["errorCode"] == code
    assert "busy" in completion["answer"]
    assert ("GPU" in completion["answer"]) is (mode == "cpu")
    _no_raw_text(completion)


@pytest.mark.parametrize("mode", [None, "cpu"])
async def test_a_model_server_that_cannot_be_reached(mode: str | None) -> None:
    completion = await _turn(_FailingModel([], _unreachable), mode)

    assert completion["errorCode"] == "model_unreachable"
    assert "GPU" not in completion["answer"]
    assert "couldn't connect to the AI model" in completion["answer"]
    _no_raw_text(completion)


async def test_a_server_error_that_is_not_a_connection_failure_keeps_its_code() -> None:
    def overloaded() -> Exception:
        return httpx.HTTPStatusError(
            "503 Service Unavailable", request=_REQUEST, response=httpx.Response(503, request=_REQUEST),
        )

    completion = await _turn(_FailingModel([], overloaded))

    assert completion["errorCode"] == "server_error"
