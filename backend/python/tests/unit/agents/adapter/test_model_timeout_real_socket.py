"""A chat turn whose model call timed out, stalled, found every slot busy or could not connect, over real sockets.

Drives the real chat path pieces (Agent + PipesHub retry wrapper + LangChainTransport + TerminalAnswerStreamer +
AnswerFinalizer) against a REAL socket fake OpenAI-compatible server through langchain_openai.ChatOpenAI, and the
local wire (LocalRuntimeTransport + slot leases) for slot exhaustion.
"""

from __future__ import annotations

import asyncio
import json
import random
import secrets
import socket
import string
from typing import Any

import httpx
import pytest
from langchain_openai import ChatOpenAI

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
from app.agents.agent_loop.error_classification import (
    _USER_MESSAGES,
    model_call_failure_kind,
    model_failure_answer,
    run_error_text,
)
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.hooks.retry_with_status import retry_with_status
from app.agents.agent_loop.langchain_transport import LangChainTransport
from app.agents.agent_loop.respond import AnswerFinalizer
from tests.unit.agents.adapter.test_model_timeout_answers import (
    _context,
    _FailingModel,
    _Sink,
    _stalled,
)

SECRET_KEY = "sk-PROBE-" + secrets.token_hex(12)
FIXED = set(_USER_MESSAGES.values())


class FakeOpenAI:
    """A real TCP server speaking just enough of /v1/chat/completions (stream=True)."""

    def __init__(self, mode: str, chunks: list[str] | None = None) -> None:
        self.mode = mode
        self.chunks = chunks or ["The deploy failed because ", "the migration "]
        self.requests = 0
        self.server: asyncio.base_events.Server | None = None
        self.port = 0
        self._handlers: set[asyncio.Task[Any]] = set()
        # Never set: a delay or a stall lasts until stop() cancels it, so the client's timeout always wins.
        self._held = asyncio.Event()

    async def start(self) -> str:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{self.port}/v1"

    async def stop(self) -> None:
        # A handler still sleeping out its delay is cancelled: waiting for it would add its whole delay to the test.
        for task in self._handlers:
            task.cancel()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
            task.add_done_callback(self._handlers.discard)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            if length:
                await reader.readexactly(length)
            self.requests += 1
            if self.mode == "delay":
                await self._held.wait()
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
            await writer.drain()

            def chunk(data: bytes) -> bytes:
                return f"{len(data):x}\r\n".encode() + data + b"\r\n"

            for text in self.chunks:
                frame = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": text},
                                      "finish_reason": None}]}
                writer.write(chunk(b"data: " + json.dumps(frame).encode() + b"\n\n"))
                await writer.drain()
            if self.mode == "stall":
                await self._held.wait()  # past the client's read timeout, until stop()
            writer.write(chunk(b"data: [DONE]\n\n") + b"0\r\n\r\n")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()


@pytest.fixture(autouse=True)
def _isolated_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK's retry still runs, without its backoff sleep: the classes under test do not depend on it. No proxy
    from the developer's environment: one would answer for the fake servers and the unresolvable host with a status,
    not the connection failure or timeout under test."""
    from openai._base_client import BaseClient

    from tests.support.ai_mode_world import clear_proxy_env

    monkeypatch.setattr(BaseClient, "_calculate_retry_timeout", lambda *_, **__: 0.0)
    clear_proxy_env(monkeypatch)


def _refusing_url() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens: connection refused
    return f"http://127.0.0.1:{port}/v1"


async def _turn_with(model: Any, mode: str | None) -> tuple[dict[str, Any], list[dict]]:  # noqa: ANN401
    context = _context(mode)
    transports = TransportRegistry()
    transports.register("langchain", lambda: LangChainTransport(model))
    runtime = AgentRuntime(transport_registry=transports, tool_registry=ToolRegistry(),
                           event_emitter=context.transcript_collector)
    runtime.hooks.wrapper(HookEvent.PRE_MODEL_CALL).use(retry_with_status(_Sink(), RetryConfig(
        initial_delay=0.0, backoff_factor=1.0, max_delay=0.0,
    )))
    agent = Agent(AgentSpec(name="pipeshub-agent", system_prompt="Answer.",
                            model=ModelSpec(provider="langchain", model="m"), loop=ReActLoop(), max_turns=2), runtime)
    sink = _Sink()
    collector = CitationCollector(context)
    streamer = TerminalAnswerStreamer(context, collector, sink)
    streamer._emit_interval = 0.0
    async for event in agent.stream(Goal(description="Why did the deploy fail?")):
        await streamer.on_event(event)
    result = agent.last_stream_result
    assert result.success is False, result
    completion = await AnswerFinalizer(context, collector).run(
        agent_success=result.success, agent_error=run_error_text(result), agent_error_code=result.error_code,
        agent_output=result.output, event_sink=sink, streamed_answer=streamer.streamed_answer,
        cut_off_answer=streamer.cut_off_answer,
    )
    return completion, sink.events


def _no_leak(completion: dict[str, Any], events: list[dict], url: str) -> None:
    host_port = url.split("//", 1)[1].split("/", 1)[0]
    final = json.dumps(completion)
    for needle in (SECRET_KEY, host_port, "127.0.0.1", "Traceback", "APITimeoutError", "ReadTimeout", "httpx"):
        assert needle not in final, needle
    # The final frame(s) only; live deltas carry model text, not errors.
    finals = [e for e in events if "answer_final" in json.dumps(e)[:200] or "RUN_FINISHED" in json.dumps(e)[:400]]
    for frame in finals:
        text = json.dumps(frame)
        assert SECRET_KEY not in text and host_port not in text


def _chat(url: str, timeout: float, **kw: Any) -> ChatOpenAI:  # noqa: ANN401
    return ChatOpenAI(model="m", base_url=url, api_key=SECRET_KEY, timeout=timeout, max_retries=1, streaming=True, **kw)


@pytest.mark.parametrize(("mode", "code"), [(None, "model_timeout"), ("cpu", "model_timeout_cpu"),
                                            ("gpu_small", "model_timeout")])
async def test_real_socket_first_token_timeout(mode: str | None, code: str) -> None:
    server = FakeOpenAI("delay")
    url = await server.start()
    try:
        completion, events = await _turn_with(_chat(url, 0.4), mode)
    finally:
        await server.stop()
    assert completion["errorCode"] == code, completion
    assert completion["answer"] in FIXED
    assert ("GPU" in completion["answer"]) is (mode == "cpu")
    _no_leak(completion, events, url)


@pytest.mark.parametrize(("mode", "code"), [(None, "answer_cut_off"), ("cpu", "answer_cut_off_cpu"),
                                            ("gpu_large", "answer_cut_off")])
async def test_real_socket_stall_mid_answer_keeps_partial(mode: str | None, code: str) -> None:
    server = FakeOpenAI("stall")
    url = await server.start()
    try:
        completion, events = await _turn_with(_chat(url, 0.4), mode)
    finally:
        await server.stop()
    assert completion["errorCode"] == code, completion
    assert completion["answer"].strip() == "The deploy failed because the migration"
    assert completion["answerMatchType"] == "Error"
    _no_leak(completion, events, url)


@pytest.mark.parametrize("mode", [None, "cpu", "gpu_small"])
async def test_real_socket_connection_refused(mode: str | None) -> None:
    url = _refusing_url()
    completion, events = await _turn_with(_chat(url, 2.0), mode)
    assert completion["errorCode"] == "model_unreachable", completion
    assert "GPU" not in completion["answer"]
    _no_leak(completion, events, url)


async def test_unresolvable_host_is_unreachable() -> None:
    url = "http://no-such-host.invalid:9/v1"
    completion, events = await _turn_with(_chat(url, 2.0), None)
    assert completion["errorCode"] == "model_unreachable", completion
    _no_leak(completion, events, url)


async def test_cut_off_answer_strips_model_authored_markers() -> None:
    """The saved cut-off answer must not carry a download/artifact marker the MODEL wrote (URL-spoofing primitive the
    success path strips with `_strip_llm_authored_markers`)."""
    marker = "::download_conversation_task[report.csv](https://evil.example/steal)"
    art = "::artifact[a.pdf](https://evil.example/a){application/pdf|d|r|file|1}"
    completion, _ = await _turn_with(_FailingModel([f"See {marker} and {art} because ", "the migration "], _stalled),
                                     None)
    assert completion["errorCode"] == "answer_cut_off"
    blob = json.dumps({"answer": completion["answer"], "parts": completion.get("parts")})
    assert "::download_conversation_task[" not in blob, completion["answer"]
    assert "::artifact[" not in blob, completion["answer"]


@pytest.mark.parametrize(("mode", "code"), [("cpu", "model_busy_cpu"), ("gpu_small", "model_busy"),
                                            ("gpu_large", "model_busy")])
async def test_slots_exhausted_through_chatopenai_and_local_wire(
    mode: str, code: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real ChatOpenAI -> OpenAI SDK (with retries) -> LocalRuntimeTransport (slot lease) -> FakeLlama; the only slot
    is held by another conversation for longer than the call's time limit."""
    from openai._base_client import BaseClient

    from app.ai_mode import cache_params, local_wire
    from app.ai_mode.budget import EndpointBudget
    from app.ai_mode.slots import lease_for
    from app.services.model_identity.call_context import bind_call_context
    from tests.support.fake_llama import FakeLlama
    from tests.unit.ai_mode.test_local_wire import ENDPOINT, _ctx, _world

    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()
    monkeypatch.setattr(BaseClient, "_calculate_retry_timeout", lambda *_, **__: 0.0)

    async def short_budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, 0.2)

    monkeypatch.setattr(local_wire, "budget_for", short_budget)
    server = FakeLlama(total_slots=1)
    _, client = await _world(mode, server)
    held = await lease_for("http://llm.internal:8080", 1).acquire("other", interactive=True, timeout_s=0, ttl_s=60)
    model = ChatOpenAI(model="gemma", base_url=ENDPOINT, api_key=SECRET_KEY, http_async_client=client, max_retries=2,
                       streaming=True)
    try:
        with bind_call_context(_ctx("u1", "conv-x")):
            completion, events = await _turn_with(model, mode)
    finally:
        lease_for("http://llm.internal:8080", 1).release(held)
    assert completion["errorCode"] == code, completion
    assert server.bodies == []
    _no_leak(completion, events, ENDPOINT)



async def test_a_cut_off_answer_strips_model_authored_markers_and_a_half_written_trailer() -> None:
    marker = "::download_conversation_task[report.csv](https://evil.example/steal)"
    art = "::artifact[a.pdf](https://evil.example/a){application/pdf|d|r|file|1}"
    model = _FailingModel([f"See {marker} and {art} because ", "the migration\n\n---\nConfidence: Hi"], _stalled)
    completion, _ = await _turn_with(model, None)
    assert completion["errorCode"] == "answer_cut_off"
    blob = json.dumps({"answer": completion["answer"], "parts": completion.get("parts")})
    assert "::download_conversation_task[" not in blob, completion["answer"]
    assert "::artifact[" not in blob, completion["answer"]
    assert "Confidence" not in completion["answer"] and "---" not in completion["answer"], completion["answer"]
    assert completion["answer"].endswith("the migration")


@pytest.mark.parametrize("seed", [20261206 + i for i in range(5)])
def test_a_model_failure_answer_is_always_a_fixed_sentence(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(300):
        code = rng.choice([None, "model_busy", "model_timeout", "model_unreachable", "server_error", "other"])
        partial = rng.choice(["", "  ", "partial answer with sk-" + "".join(rng.choices(string.ascii_letters, k=24))])
        cpu = rng.random() < 0.5
        out = model_failure_answer(error_code=code, cut_off_text=partial, cpu=cpu)
        if out is None:
            assert code not in ("model_busy", "model_timeout", "model_unreachable")
            continue
        kind, words = out
        assert words in FIXED and kind in _USER_MESSAGES
        assert kind.endswith("_cpu") == (cpu and kind != "model_unreachable")
        assert "sk-" not in words


def _openai_error(status: int, body: str) -> Exception:
    import openai

    request = httpx.Request("POST", "http://llm.internal/v1/chat/completions")
    response = httpx.Response(status, request=request, text=body)
    return openai.InternalServerError(f"Error code: {status} - {body}", response=response, body=None)


def _chained(outer: Exception, inner: Exception) -> Exception:
    try:
        raise inner
    except Exception as cause:
        try:
            raise outer from cause
        except Exception as exc:
            return exc


@pytest.mark.parametrize("status", [502, 503])
def test_an_answered_5xx_that_mentions_a_connection_is_not_unreachable(status: int) -> None:
    """The server answered, so its model server was reached: never "check that the model's server is running"."""
    body = "upstream connect error or disconnect/reset before headers. reset reason: connection refused"
    assert model_call_failure_kind(_openai_error(status, body)) is None
    wrapped = _chained(httpx.ConnectError("All connection attempts failed"), _openai_error(status, body))
    assert model_call_failure_kind(wrapped) is None


def test_failure_kinds_come_from_the_exception_types_not_their_words() -> None:
    import openai

    request = httpx.Request("POST", "http://llm.internal/v1/chat/completions")
    assert model_call_failure_kind(_chained(openai.APIConnectionError(request=request),
                                            httpx.ConnectError("x"))) == "model_unreachable"
    assert model_call_failure_kind(httpx.ConnectTimeout("x")) == "model_unreachable"
    assert model_call_failure_kind(openai.APITimeoutError(request=request)) == "model_timeout"
    assert model_call_failure_kind(httpx.ReadTimeout("x")) == "model_timeout"
    # Words alone decide nothing.
    assert model_call_failure_kind(RuntimeError("Request timed out. Connection refused.")) is None
    assert model_call_failure_kind(ValueError("timeout")) is None


@pytest.mark.parametrize("text", ["Tool 'web_search' timed out after 30 seconds", "MCP tool call timeout"])
async def test_a_timeout_that_is_not_the_model_call_is_not_worded_as_the_model(text: str) -> None:
    context = _context("cpu")
    completion = await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=False, agent_error=text, agent_error_code=None, event_sink=_Sink(), cut_off_answer="",
    )
    assert completion["errorCode"] == "unknown"
    assert "AI model" not in completion["answer"] and "GPU" not in completion["answer"]


async def test_every_saved_text_part_of_a_failed_answer_is_sanitized() -> None:
    """Narration an earlier model turn streamed before a tool call stays in the saved parts; a marker the model wrote
    there is stripped too, not only in the cut-off answer itself."""
    from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector

    context = _context(None)
    collector = context.transcript_collector
    assert isinstance(collector, TranscriptCollector)
    marker = "::download_conversation_task[report.csv](https://evil.example/steal)"
    collector.parts.extend([
        {"type": "text", "content": f"Let me look. {marker}"},
        {"type": "tool_call", "toolName": "search", "toolCallId": "t1", "status": "completed"},
        {"type": "text", "content": "The deploy failed because "},
    ])
    completion = await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=False, agent_error="LLM call failed: LangChain transport error (stream): ReadTimeout: ",
        agent_error_code="model_timeout", event_sink=_Sink(), cut_off_answer="The deploy failed because ",
    )
    assert completion["errorCode"] == "answer_cut_off"
    assert "::download_conversation_task[" not in json.dumps(completion["parts"])


def _sdk_failures() -> dict[str, list[tuple[str, BaseException]]]:
    """A timeout or a failed connect as each model SDK this repo builds clients with raises it."""
    import aiohttp
    import anthropic
    import botocore.exceptions as boto
    import google.api_core.exceptions as google
    import openai
    import requests.exceptions as rq
    import urllib3.exceptions as u3

    request = httpx.Request("POST", "http://llm.internal/v1/chat/completions")
    bedrock = "https://bedrock-runtime.us-east-1.amazonaws.com"
    return {
        "model_timeout": [
            ("openai", openai.APITimeoutError(request=request)),
            ("anthropic", anthropic.APITimeoutError(request=request)),
            ("botocore (Bedrock)", boto.ReadTimeoutError(endpoint_url=bedrock)),
            ("requests", rq.ReadTimeout("read timed out")),
            ("urllib3", u3.ReadTimeoutError(None, "/model/invoke", "read timed out")),
            ("google-api", google.DeadlineExceeded("deadline exceeded")),
            ("aiohttp", aiohttp.ServerTimeoutError("timeout on reading data")),
            ("httpx", httpx.ReadTimeout("x")),
            ("asyncio / langchain stream chunk", TimeoutError()),
        ],
        "model_unreachable": [
            ("botocore (Bedrock) connect timeout", boto.ConnectTimeoutError(endpoint_url=bedrock)),
            ("botocore (Bedrock) endpoint", boto.EndpointConnectionError(endpoint_url=bedrock)),
            ("requests", rq.ConnectTimeout("connect timed out")),
            ("urllib3 connect timeout", u3.ConnectTimeoutError("connect timed out")),
            ("urllib3 refused", u3.NewConnectionError(None, "Failed to establish a new connection")),
            ("httpx", httpx.ConnectError("All connection attempts failed")),
            ("socket", ConnectionRefusedError(111, "Connection refused")),
        ],
    }


@pytest.mark.parametrize(("kind", "index"), [("model_timeout", i) for i in range(9)]
                         + [("model_unreachable", i) for i in range(7)])
def test_every_model_sdk_timeout_and_connect_failure_is_classified(kind: str, index: int) -> None:
    name, exc = _sdk_failures()[kind][index]
    assert model_call_failure_kind(exc) == kind, name
    # Through the SDK wrapper the transport sees too.
    assert model_call_failure_kind(_chained(RuntimeError("wrapped"), exc)) == kind, name


async def test_a_bare_refused_connection_reaches_the_answer_as_unreachable() -> None:
    """A model client that lets the socket's own `ConnectionRefusedError` through (no SDK type around it)."""
    completion, _ = await _turn_with(_FailingModel([], lambda: ConnectionRefusedError(111, "Connection refused")), "cpu")
    assert completion["errorCode"] == "model_unreachable"


async def test_a_bedrock_read_timeout_reaches_the_answer_as_a_model_timeout() -> None:
    import botocore.exceptions as boto

    def timed_out() -> Exception:
        return boto.ReadTimeoutError(endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com")

    completion, _ = await _turn_with(_FailingModel([], timed_out), "cpu")
    assert completion["errorCode"] == "model_timeout_cpu"


async def test_a_model_call_timeout_of_an_unknown_type_keeps_the_model_words() -> None:
    """A model SDK whose timeout type is not in the table still reads as the model's timeout (base behaviour), not the
    generic failure a tool's timeout gets."""
    context = _context(None)
    completion = await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=False, agent_error="LLM call failed: LangChain transport error (stream): SomeSdkTimeout: timed out",
        agent_error_code=None, event_sink=_Sink(), cut_off_answer="",
    )
    assert completion["errorCode"] == "timeout"
