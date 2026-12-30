"""A server that refuses the reasoning effort of a request gets the nearest one it takes (`app/utils/refused_effort.py`)."""

# ruff: noqa: ANN401 - models and servers of any kind
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import pytest

from app.api.routes.health import perform_llm_health_check
from app.services.llm_gateway import wire
from app.utils import refused_effort
from app.utils.aimodels import background_settings, get_generator_model

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

VLLM = "Unexpected reasoning effort {}. Supported types are xhigh (default), medium, and low."
OPENAI = "Unsupported value: 'reasoning_effort' does not support '{}' with this model. Supported values are: 'low' and 'high'."
PYDANTIC = "[{{'type': 'literal_error', 'loc': ('body', 'reasoning_effort'), 'msg': \"Input should be 'low', 'medium' or 'high'\", 'input': '{}'}}]"
QWEN = "nvidia/Qwen3.8-Flash-Next-FP4"


@dataclass
class Server:
    """An OpenAI-compatible server that takes the efforts in ``takes`` and answers any other with ``refusal``."""

    takes: tuple[str | None, ...]
    refusal: str = VLLM
    status: int = 400
    url: str = ""
    efforts: list[str | None] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)

    def answer(self, body: dict[str, Any]) -> tuple[int, bytes, str]:
        effort = body.get("reasoning_effort")
        self.efforts.append(effort)
        self.bodies.append(body)
        if effort not in self.takes:
            error = {"message": self.refusal.format(effort), "type": "BadRequestError", "param": None, "code": self.status}
            return self.status, json.dumps({"error": error}).encode(), "application/json"
        base = {"id": "1", "created": 1, "model": body["model"]}
        if body.get("stream"):
            chunk = {**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
            return 200, f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode(), "text/event-stream"
        choice = {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        return 200, json.dumps({**base, "object": "chat.completion", "choices": [choice]}).encode(), "application/json"


@pytest.fixture
def serve() -> Iterator[Callable[..., Server]]:
    running: list[ThreadingHTTPServer] = []

    def start(*takes: str | None, **options: Any) -> Server:
        server = Server(takes, **options)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                status, content, kind = server.answer(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *_: object) -> None: ...

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        running.append(http)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        server.url = f"http://127.0.0.1:{http.server_port}/v1"
        return server

    refused_effort.REMEMBERED.clear()
    yield start
    for http in running:
        http.shutdown()
        http.server_close()
    refused_effort.REMEMBERED.clear()


def entry(server: Server, model: str = "some-model", **fields: Any) -> dict[str, Any]:
    configuration = {"model": model, "endpoint": server.url, "apiKey": "k"}
    return {"provider": "openAICompatible", "isReasoning": True, "configuration": configuration, **fields}


def model_of(server: Server, effort: str | None, model: str = "some-model", **fields: Any) -> Any:
    return get_generator_model("openAICompatible", entry(server, model, **fields), None, effort, 0)


async def test_every_way_of_calling_recovers_and_the_next_call_starts_with_what_the_server_takes(serve: Any) -> None:
    async def ainvoke(m: Any) -> str:
        return (await m.ainvoke("hi")).content

    async def invoke(m: Any) -> str:
        return m.invoke("hi").content

    async def astream(m: Any) -> str:
        return "".join([c.content async for c in m.astream("hi")])

    async def stream(m: Any) -> str:
        return "".join(c.content for c in m.stream("hi"))

    for call in (ainvoke, invoke, astream, stream):
        server = serve("xhigh", "medium", "low")
        assert await call(model_of(server, "high")) == "ok"
        assert server.efforts == ["high", "xhigh"], call.__name__
        first, again = server.bodies
        assert {**first, "reasoning_effort": None} == {**again, "reasoning_effort": None}, "nothing else changes"
        assert await call(model_of(server, "high")) == "ok"
        assert server.efforts[2:] == ["xhigh"], "asked once"


async def test_the_harness_transport_sends_through_the_same_recovery(serve: Any) -> None:
    from app.agent_loop_lib.core.messages import UserMessage
    from app.agents.agent_loop.direct_transport import build_direct_transport

    server = serve("xhigh", "medium", "low")
    transport = build_direct_transport(model_of(server, "high"), model_name="some-model")
    assert transport is not None
    reply = await transport.complete([UserMessage(content="hi")])
    assert reply.message.text == "ok" and server.efforts == ["high", "xhigh"]


async def test_a_server_reached_through_a_proxy_is_recovered_from_too(serve: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = serve("xhigh", "medium", "low")
    monkeypatch.setenv("HTTP_PROXY", proxy.url.removesuffix("/v1"))
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    behind = Server((), url="http://192.0.2.7:8000/v1")
    assert (await model_of(behind, "high").ainvoke("hi")).content == "ok"
    assert proxy.efforts == ["high", "xhigh"]


@pytest.mark.parametrize("asked,takes,refusal,sent", [
    ("medium", ("low", "high"), OPENAI, ["medium", "low"]),
    ("max", ("low", "medium", "high"), PYDANTIC, ["xhigh", "high"]),
    # Groq's words for Qwen 3.8, which name no value: the neighbours are tried.
    ("max", ("low", "medium", "high"), "invalid Qwen3.8 reasoning_effort", ["xhigh", "high"]),
    ("high", ("low", "medium"), "reasoning_effort {} is not supported", ["high", "xhigh", "medium"]),
])
def test_the_nearest_effort_the_server_takes(serve: Any, asked: str, takes: tuple[str], refusal: str, sent: list[str]) -> None:
    server = serve(*takes, refusal=refusal)
    assert model_of(server, asked).invoke("hi").content == "ok"
    assert server.efforts == sent


@pytest.mark.parametrize("refusal", [
    "Unsupported parameter: 'reasoning_effort' is not supported with this model.",
    "Function tools with reasoning_effort are not supported for this model in /v1/chat/completions. "
    "To use function tools, use /v1/responses or set reasoning_effort to 'none'.",
    "The input is too long: high-resolution images count as xhigh.",
])
def test_any_other_refusal_reaches_the_caller_after_one_request(serve: Any, refusal: str) -> None:
    server = serve("low", None, refusal=refusal)
    with pytest.raises(Exception, match=refusal[:20]):
        model_of(server, "high").invoke("hi")
    assert server.efforts == ["high"]


def test_an_error_about_something_else_is_not_asked_again_without_the_effort(serve: Any) -> None:
    server = serve(None, refusal="Invalid image: unknown format")
    with pytest.raises(Exception, match="Invalid image"):
        model_of(server, "none", allowDisabledReasoning=True).invoke("hi")
    assert server.efforts == ["none"]


async def test_when_no_effort_is_taken_the_caller_sees_the_refusal_of_the_one_asked_for(serve: Any) -> None:
    server = serve(refusal="This model does not support reasoning_effort '{}'")
    with pytest.raises(Exception, match="reasoning_effort 'high'"):
        model_of(server, "high").invoke("hi")
    with pytest.raises(Exception, match="reasoning_effort 'high'"):
        await model_of(server, "high").ainvoke("hi")


def test_a_recovered_refusal_is_not_a_failed_send(serve: Any) -> None:
    server = serve("xhigh")
    model = model_of(server, "high")
    wire.install_wire_hooks(model, "openAICompatible")
    with wire.metered(wire.SendMeter(allowance=1)), wire.wire_scope() as outcome:
        assert model.invoke("hi").content == "ok"
    assert (server.efforts, outcome.requests, outcome.statuses) == (["high", "xhigh"], 1, [200])


class _WatchedLock:
    """A lock that tells when a second thread has asked for it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._asked: list[int] = []
        self.wanted_twice = threading.Event()

    def __enter__(self) -> None:
        self._asked.append(threading.get_ident())
        if len(self._asked) > 1:
            self.wanted_twice.set()
        self._lock.acquire()

    def __exit__(self, *_: object) -> None:
        self._lock.release()


def test_a_client_shared_by_models_built_at_once_is_wrapped_once(serve: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    server = serve(refusal="invalid reasoning_effort")
    client = httpx.Client()
    lock, wrap, wrapped_while_wanted = _WatchedLock(), refused_effort._wrap_send, []

    def wrap_once_the_other_thread_asks(shared: httpx.Client) -> None:
        wrapped_while_wanted.append(lock.wanted_twice.wait(timeout=5))
        wrap(shared)

    monkeypatch.setattr(refused_effort, "_installing", lock)
    monkeypatch.setattr(refused_effort, "_wrap_send", wrap_once_the_other_thread_asks)
    threads = [threading.Thread(target=refused_effort._install, args=(client,), daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert wrapped_while_wanted == [True]
    with client:
        client.post(f"{server.url}/chat/completions", json={"model": "m", "reasoning_effort": "high"})
    assert len(server.efforts) == 1 + refused_effort._MAX_RESENDS


def test_a_server_that_refuses_every_effort_is_not_asked_forever_and_nothing_is_remembered(serve: Any) -> None:
    server = serve(refusal="invalid reasoning_effort")
    for _ in range(2):
        with pytest.raises(Exception, match="invalid reasoning_effort"):
            model_of(server, "high").invoke("hi")
    assert server.efforts == ["high", "xhigh", "medium", "low"] * 2


def test_a_server_that_refuses_the_efforts_it_lists_is_asked_four_times_at_most(serve: Any) -> None:
    server = serve(refusal="Unsupported reasoning_effort {}. Supported values are: minimal, low, medium, high, xhigh, max.")
    with pytest.raises(Exception, match="Unsupported reasoning_effort high"):
        model_of(server, "high").invoke("hi")
    assert server.efforts == ["high", "xhigh", "medium", "max"]


def test_what_one_server_or_model_refuses_says_nothing_of_another(serve: Any) -> None:
    strict, open_ = serve("xhigh"), serve("high")
    model_of(strict, "high").invoke("hi")
    model_of(open_, "high").invoke("hi")
    model_of(strict, "high", model="other").invoke("hi")
    assert (strict.efforts, open_.efforts) == (["high", "xhigh", "high", "xhigh"], ["high"])


def test_a_remembered_effort_that_is_refused_later_is_learned_again_and_forgotten_in_time(
    serve: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = serve("xhigh", "medium", "low")
    model_of(server, "high").invoke("hi")
    server.takes, server.refusal = ("low", "high"), OPENAI
    model_of(server, "high").invoke("hi")
    assert server.efforts[2:] == ["xhigh", "high"]
    now = refused_effort.time.monotonic()
    server.takes, server.refusal = ("xhigh",), VLLM
    model_of(server, "high").invoke("hi")
    server.takes = ("high",)
    monkeypatch.setattr(refused_effort.time, "monotonic", lambda: now + refused_effort._REMEMBERED_S + 60)
    model_of(server, "high").invoke("hi")
    assert server.efforts[-1] == "high" and server.efforts[-2] == "xhigh"


# -- the reported model ------------------------------------------------------------------------------------------------


async def test_the_settings_check_passes_for_qwen_38_on_vllm_with_reasoning_on(serve: Any) -> None:
    from app.api.routes.health import perform_llm_health_check

    server = serve("xhigh", "medium", "low")
    answer = await perform_llm_health_check(entry(server, QWEN), logging.getLogger("test"))
    assert answer.status_code == 200, answer.body
    assert set(server.efforts) == {"xhigh"}, "no request is refused on the way"


async def _indexing_model(server: Server, monkeypatch: pytest.MonkeyPatch, **fields: Any) -> Any:
    from unittest.mock import AsyncMock

    from app.utils import llm

    monkeypatch.setattr(llm, "require_placement", AsyncMock())
    monkeypatch.setattr(llm, "_guarded", AsyncMock(side_effect=lambda _service, model: model))
    model, config = await llm.get_llm(MagicMock(), [entry(server, QWEN, **fields)], reasoning_effort="low")
    assert config["isReasoning"] is fields.get("isReasoning", True), "callers see the entry as it is saved"
    return model


@pytest.mark.parametrize("reasoning,takes,refusal,sent", [
    (True, ("xhigh", "medium", "low"), VLLM, ["low"]),
    # Unticked: no thinking, where the server can turn it off,
    (False, ("none", "xhigh", "medium", "low"), VLLM, ["none"]),
    # the least it takes where it cannot,
    (False, ("xhigh", "medium", "low"), VLLM, ["none", "low"]),
    (False, ("low", "high"), "Reasoning is mandatory for this endpoint and cannot be disabled.", ["none", "low"]),
    (False, ("xhigh", "medium", "low"), "Disabling thinking is not supported.", ["none", "low"]),
    # and as before where the server knows no such setting, whatever its words.
    (False, (None,), "Unsupported parameter: 'reasoning_effort'", ["none", None]),
    (False, (None,), "Extra inputs are not permitted", ["none", None]),
])
async def test_indexing_never_runs_at_the_servers_highest_effort(
    serve: Any, monkeypatch: pytest.MonkeyPatch, reasoning: bool, takes: tuple[str | None], refusal: str, sent: list[str | None],
) -> None:
    server = serve(*takes, refusal=refusal)
    model = await _indexing_model(server, monkeypatch, isReasoning=reasoning)
    assert model.invoke("hi").content == "ok" and server.efforts == sent
    assert model.invoke("hi").content == "ok" and server.efforts == [*sent, sent[-1]]


def test_chat_with_reasoning_off_sends_no_effort_as_before(serve: Any) -> None:
    server = serve(None)
    model_of(server, "high", isReasoning=False).invoke("hi")
    assert server.efforts == [None]


@pytest.mark.parametrize("provider,fields,effort", [
    ("openAICompatible", {"isReasoning": True}, "low"),
    ("openAICompatible", {}, None),
    ("openAI", {}, "low"),
    ("anthropic", {}, "low"),
    ("openAICompatible", {"configuration": {"model": "gpt-6", "endpoint": "https://gateway.example/v1"}}, "low"),
    ("openAICompatible", {"configuration": {"model": "gpt-4o", "endpoint": "https://api.openai.com/v1"}}, "low"),
])
def test_background_settings_change_only_an_unticked_model_on_a_compatible_server(
    provider: str, fields: dict[str, Any], effort: str | None,
) -> None:
    config = {"configuration": {"model": "m", "endpoint": "https://llm.example/v1"}, **fields}
    assert background_settings(provider, config, effort) == (config, effort)


def check(server: Server, effort: str, **fields: Any) -> dict[str, Any]:
    config = entry(server, **{"checkReasoningEffort": True, **fields})
    config["configuration"]["customReasoningEffort"] = effort
    return config


async def health_of(config: dict[str, Any]) -> tuple[int, str]:
    response = await perform_llm_health_check(config, logging.getLogger("test"))
    return response.status_code, json.loads(response.body)["message"]


async def test_saving_a_custom_effort_the_server_refuses_shows_its_refusal(serve: Any) -> None:
    server = serve("low", "high", refusal=OPENAI)
    status, message = await health_of(check(server, "xhigh"))
    assert status == 400
    assert message.endswith('refused the custom reasoning effort "xhigh" for some-model. It says it takes: low, high.')
    assert set(server.efforts) == {"xhigh"}


async def test_every_probe_of_the_settings_check_sends_the_custom_effort_as_typed(serve: Any) -> None:
    server = serve("max", refusal=OPENAI)
    refused_effort.REMEMBERED.put((f"{server.url}/chat/completions", "some-model", "max"), "high")
    status, _ = await health_of(check(server, "max"))
    assert status == 200
    assert len(server.efforts) > 1 and set(server.efforts) == {"max"}
    # Chat does not go on with what an earlier refusal had taught.
    get_generator_model("openAICompatible", check(server, "max"), None, None, 0).invoke("hi")
    assert server.efforts[-1] == "max"


async def test_rotating_a_key_is_not_blocked_by_a_custom_effort_the_server_no_longer_takes(serve: Any) -> None:
    server = serve("high", refusal=OPENAI)
    status, _ = await health_of(check(server, "xhigh", checkReasoningEffort=False))
    assert status == 200 and server.efforts[:2] == ["xhigh", "high"]


def test_chat_recovers_when_the_server_stops_taking_the_custom_effort(serve: Any) -> None:
    server = serve("high", refusal=OPENAI)
    assert get_generator_model("openAICompatible", check(server, "xhigh"), None, None, 0).invoke("hi").content == "ok"
    assert server.efforts == ["xhigh", "high"]


def test_a_custom_effort_of_the_servers_own_is_sent_and_its_refusal_is_shown(serve: Any) -> None:
    server = serve("deep")
    assert get_generator_model("openAICompatible", check(server, "deep"), None, None, 0).invoke("hi").content == "ok"
    with pytest.raises(Exception, match="deeper"):
        get_generator_model("openAICompatible", check(server, "deeper"), None, None, 0).invoke("hi")
    assert server.efforts == ["deep", "deeper"]


@pytest.mark.parametrize(
    ("effort", "fields", "says"),
    [
        ("very deep", {}, "not valid"),
        ("None", {}, "cannot be 'none'"),
        (7, {}, "not valid"),
        ("xhigh", {"locality": "local"}, "local model"),
    ],
)
async def test_a_custom_effort_that_cannot_be_sent_is_refused_before_the_server_is_asked(
    serve: Any, effort: Any, fields: dict[str, Any], says: str,
) -> None:
    server = serve(None, "xhigh")
    status, message = await health_of(check(server, effort, **fields))
    assert status == 400 and says in message
    assert server.efforts == []


@pytest.mark.parametrize(
    ("refusal", "shown"),
    [
        (VLLM.format("ultra"), ["xhigh", "medium", "low"]),
        (OPENAI.format("ultra"), ["low", "high"]),
        (PYDANTIC.format("ultra"), ["low", "medium", "high"]),
        ("reasoning_effort: Supported values are 'deep', 'deeper'", ["deep", "deeper"]),
        ("reasoning effort: supported values are 'x-high'", ["x-high"]),
        ("reasoning_effort: Supported values are x-high", ["x-high"]),
        ("reasoning_effort must be deep.", ["deep"]),
        ("reasoning_effort is not supported here", []),
        ("reasoning_effort is not supported; use x-high instead", []),
        ('reasoning_effort must be one of ["Deep-Think_2.0", "fast"]', ["Deep-Think_2.0", "fast"]),
        ("Invalid reasoning_effort. Supported reasoning efforts: shallow, deep, or deepest.", ["shallow", "deep", "deepest"]),
        ("reasoning_effort 'ultra' is not supported by this model", []),
        ("reasoning_effort is not supported with this model; only high works", ["high"]),
        ("The model does not exist. Supported values are: 'low'", None),
    ],
)
def test_the_values_a_refusal_lists_are_shown_whole(refusal: str, shown: list[str] | None) -> None:
    assert refused_effort.accepted_efforts(refusal) == shown


@pytest.mark.timeout(5)
@pytest.mark.parametrize("filler", [" ", "a, ", "supported ", "a", "a and ", "'", "or "])
def test_a_long_answer_is_read_quickly(filler: str) -> None:
    refused_effort.accepted_efforts("reasoning effort supported " + filler * 50_000)
