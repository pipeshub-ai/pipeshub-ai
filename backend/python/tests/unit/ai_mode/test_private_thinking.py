"""Thinking in a Private mode: off unless the asker chose a reasoning effort; then turned on per request on llama.cpp,
capped on the server, with the answer keeping its own output limit and the call its time.

The server side (that `chat_template_kwargs.enable_thinking` and `thinking_budget_tokens` work per request on the
pinned llama.cpp with `--reasoning off`) is checked by hand against a real server.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from typing import Any

import httpx
import pytest

from app.ai_mode import cache_params, local_wire, runtime
from app.ai_mode.budget import (
    STARTING_BUDGETS,
    THINKING_TOKENS_BY_EFFORT,
    UNCHANGED,
    EndpointBudget,
    budget_for,
    thinking_tokens_for,
)
from app.ai_mode.caps import CapsStore, EndpointCaps
from app.ai_mode.local_wire import LocalRuntimeTransport
from app.services.model_identity.call_context import ModelCallContext, bind_call_context
from app.services.model_identity.principal import user_principal
from app.services.model_identity.workload import Workload
from tests.support.ai_mode_world import ModeConfig
from tests.support.fake_llama import FakeLlama

ENDPOINT = "http://llm.internal:8080/v1"
LOCAL = {
    "provider": "openAICompatible", "modelKey": "k1", "isDefault": True, "locality": "local", "isReasoning": True,
    "configuration": {"endpoint": ENDPOINT, "model": "gemma", "apiKey": "server-key"},
}
CLOUD = {
    "provider": "openAICompatible", "modelKey": "k2", "isDefault": True, "isReasoning": True,
    "configuration": {"endpoint": "https://api.example.com/v1", "model": "gemma", "apiKey": "server-key"},
}
STATIC = {"role": "system", "content": "You answer from the evidence only. Cite every claim."}
THINKING_KEYS = ("chat_template_kwargs", "thinking_budget_tokens")


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()
    local_wire.reset_for_tests()
    runtime.reset_for_tests()
    # What the agent's prompt strategy does: it names its stable block, the only text conversations may share.
    cache_params.declare_shared_prefix(STATIC["content"])


async def _client(mode: str, server: FakeLlama, *, kind: str = "llama_cpp") -> httpx.AsyncClient:
    config = ModeConfig(mode, ai_models={"llm": [LOCAL]})
    runtime.remember_config_service(config)
    await CapsStore(config).put(ENDPOINT, EndpointCaps(kind, server.n_ctx, server.total_slots, "g", "b", 1e12))
    client = httpx.AsyncClient(transport=server.transport())
    client._transport = LocalRuntimeTransport(client._transport, ENDPOINT, LOCAL)
    # The process keeps the configuration service by weak reference: the client holds it for the test.
    client.config_service = config  # type: ignore[attr-defined]
    return client


async def _send(client: httpx.AsyncClient, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "what is the policy?"}],
            "max_tokens": 4000, "stream": False, **extra}
    ctx = ModelCallContext(principal=user_principal({"userId": "u1", "orgId": "org-1"}), workload=Workload.CHAT,
                           conversation_id="c1")
    with bind_call_context(ctx):
        response = await client.post(f"{ENDPOINT}/chat/completions", json=body)
        await response.aread()
    return body


class TestTheBudget:
    def test_cpu_and_gpu_small_cap_thinking_and_cloud_does_not(self) -> None:
        assert STARTING_BUDGETS["cpu"].thinking_tokens == 256
        assert STARTING_BUDGETS["gpu_small"].thinking_tokens == 1_024
        assert STARTING_BUDGETS["gpu_large"].thinking_tokens is None
        assert UNCHANGED.thinking_tokens is None

    @pytest.mark.parametrize("effort", [None, "", "none", "off", 3])
    def test_no_choice_is_no_thinking(self, effort: object) -> None:
        for budget in STARTING_BUDGETS.values():
            assert thinking_tokens_for(budget, effort) is None

    def test_a_choice_is_capped_by_the_mode_then_by_the_effort(self) -> None:
        assert thinking_tokens_for(STARTING_BUDGETS["cpu"], "max") == 256
        assert thinking_tokens_for(STARTING_BUDGETS["gpu_small"], "high") == 1_024
        assert thinking_tokens_for(STARTING_BUDGETS["gpu_large"], "low") == 1_024
        assert thinking_tokens_for(STARTING_BUDGETS["gpu_large"], "medium") == 2_048
        assert thinking_tokens_for(STARTING_BUDGETS["gpu_large"], "high") == 4_096

    def test_an_unknown_effort_gets_the_smallest_budget(self) -> None:
        assert thinking_tokens_for(STARTING_BUDGETS["gpu_large"], "turbo") == min(THINKING_TOKENS_BY_EFFORT.values())

    async def test_a_probe_lowers_the_thinking_cap_and_never_raises_it(self) -> None:
        class _Probe:
            def __init__(self, thinking: int) -> None:
                self.thinking = thinking

            async def probed(self, mode: str, model_key: str | None) -> EndpointBudget:
                return EndpointBudget(None, None, None, None, None, thinking_tokens=self.thinking)

        class _Resolved:
            mode, private = "cpu", True

        assert (await budget_for(_Resolved(), probe=_Probe(100))).thinking_tokens == 100  # type: ignore[arg-type]
        assert (await budget_for(_Resolved(), probe=_Probe(9_000))).thinking_tokens == 256  # type: ignore[arg-type]


class TestTheWire:
    async def test_no_choice_sends_no_thinking_switch_and_only_the_existing_changes(self) -> None:
        """Golden: with thinking off the wire adds exactly what it added before thinking existed (salt, output limit,
        slot, cache_prompt), byte for byte in the same order."""
        server = FakeLlama()
        client = await _client("cpu", server)
        body = await _send(client, reasoning_effort="none")
        [sent] = server.bodies
        assert not any(key in sent for key in THINKING_KEYS)
        shared, salted = sent["messages"][0], sent["messages"][1]["content"]
        # The stable block goes out shared: the org's salt line, then the block, nothing else.
        assert shared["role"] == "system" and shared["content"].startswith("<organization id=")
        assert shared["content"].endswith("/>\n" + STATIC["content"])
        expected = {**body, "messages": [shared, {"role": "user", "content": salted}], "max_tokens": 500,
                    "id_slot": sent["id_slot"], "cache_prompt": True}
        assert sent == expected and list(sent) == list(expected)
        assert salted.endswith("\nwhat is the policy?")

    async def test_a_request_without_any_effort_is_also_off(self) -> None:
        server = FakeLlama()
        await _send(await _client("cpu", server))
        assert not any(key in server.bodies[0] for key in THINKING_KEYS)

    @pytest.mark.parametrize(("mode", "effort", "cap", "answer"), [
        ("cpu", "high", 256, 500), ("gpu_small", "low", 1_024, 1_000), ("gpu_large", "medium", 2_048, 2_000),
    ])
    async def test_a_choice_turns_thinking_on_with_its_cap_on_top_of_the_answer(
        self, mode: str, effort: str, cap: int, answer: int,
    ) -> None:
        # A slot as large as the mode needs: a smaller one clamps the mode down to cpu.
        server = FakeLlama(n_ctx=65_536)
        await _send(await _client(mode, server), reasoning_effort=effort,
                    chat_template_kwargs={"keep": "me"})
        [sent] = server.bodies
        assert sent["chat_template_kwargs"] == {"keep": "me", "enable_thinking": True}
        assert sent["thinking_budget_tokens"] == cap
        assert sent["max_tokens"] == answer + cap

    async def test_a_server_that_cannot_hold_the_cap_keeps_thinking_off(self) -> None:
        server = FakeLlama()
        await _send(await _client("cpu", server, kind="vllm"), reasoning_effort="high")
        [sent] = server.bodies
        assert sent["reasoning_effort"] == "none"
        assert not any(key in sent for key in THINKING_KEYS)

    async def test_cloud_sends_the_choice_untouched(self) -> None:
        server = FakeLlama()
        client = await _client("cloud", server)
        body = await _send(client, reasoning_effort="high")
        assert server.bodies == [body]

    async def test_a_thinking_call_gets_its_cap_in_extra_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """At 0.05 s the call would be ended (as test_local_wire's time-limit test shows); 256 thinking tokens at
        13 tokens a second add about 20 s, so a 0.3 s answer arrives."""

        async def tight(*_: object, **__: object) -> EndpointBudget:
            return EndpointBudget(4000, 1200, 1200, 500, 0.05, thinking_tokens=256)

        monkeypatch.setattr(local_wire, "budget_for", tight)
        server = FakeLlama()
        inner = server.transport()

        class _Slow(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                await asyncio.sleep(0.3)
                return await inner.handle_async_request(request)

        client = await _client("cpu", server)
        client._transport = LocalRuntimeTransport(_Slow(), ENDPOINT, LOCAL)
        await _send(client, reasoning_effort="high")
        with pytest.raises(httpx.ReadTimeout):
            await _send(client, reasoning_effort="none")

    async def test_a_thinking_call_never_becomes_the_prefix_slots_are_warmed_with(self) -> None:
        server = FakeLlama()
        client = await _client("cpu", server)
        await _send(client, reasoning_effort="none")
        warmed = local_wire._prefixes[local_wire.endpoint_key(ENDPOINT)].digest
        await _send(client, reasoning_effort="high")
        assert local_wire._prefixes[local_wire.endpoint_key(ENDPOINT)].digest == warmed


class TestTheModelFactory:
    """The model factory raised an explicit "none" to "low" and filled no choice with "high"; for a local model that
    made "off" an effort, which the wire would now turn into thinking."""

    def _effort(self, entry: dict[str, Any], effort: str | None) -> Any:  # noqa: ANN401
        from app.utils.aimodels import _reasoning_effort_kwargs

        return _reasoning_effort_kwargs(
            effort, entry, provider="openAICompatible", base_url=entry["configuration"]["endpoint"],
            model_name="gemma",
        ).get("reasoning_effort")

    @pytest.mark.parametrize(("effort", "sent"), [(None, "none"), ("none", "none"), ("low", "low"), ("high", "high")])
    def test_off_is_off_for_a_local_model(self, effort: str | None, sent: str) -> None:
        assert self._effort(LOCAL, effort) == sent

    def test_an_admin_default_on_a_local_model_is_a_choice(self) -> None:
        entry = {**LOCAL, "configuration": {**LOCAL["configuration"], "defaultReasoningEffort": "low"}}
        assert self._effort(entry, None) == "low"

    @pytest.mark.parametrize(("effort", "sent"), [(None, "high"), ("none", "low"), ("medium", "medium")])
    def test_a_cloud_model_is_unchanged(self, effort: str | None, sent: str) -> None:
        assert self._effort(CLOUD, effort) == sent

    def test_a_local_model_keeps_its_thinking_and_a_cloud_one_is_the_stock_class(self) -> None:
        import langchain_openai

        from app.utils import local_chat_model
        from app.utils.aimodels import get_generator_model

        local = get_generator_model("openAICompatible", LOCAL, "gemma", "high")
        cloud = get_generator_model("openAICompatible", CLOUD, "gemma", "high")
        assert type(local) is local_chat_model.ChatOpenAI and type(local).__name__ == "ChatOpenAI"
        assert type(cloud) is langchain_openai.ChatOpenAI


class TestThinkingReachesTheLoop:
    async def test_streamed_reasoning_content_becomes_thinking_events_and_the_answer_stays_text(self) -> None:
        from app.agent_loop_lib.core.messages import UserMessage
        from app.agent_loop_lib.core.streaming import TextDeltaEvent, ThinkingDeltaEvent
        from app.agents.agent_loop.langchain_transport import LangChainTransport
        from app.utils.local_chat_model import ChatOpenAI

        def chunk(delta: dict[str, Any]) -> str:
            return "data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "gemma",
                                          "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}) + "\n\n"

        sse = "".join([
            chunk({"role": "assistant", "content": None}),
            chunk({"reasoning_content": "The policy says "}),
            chunk({"reasoning_content": "14 days."}),
            chunk({"content": "Every 14 days."}),
        ]) + "data: [DONE]\n\n"

        def answer(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

        llm = ChatOpenAI(model="gemma", api_key="k", base_url=ENDPOINT, max_retries=0,
                         http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(answer)))
        events = [e async for e in LangChainTransport(llm, model_name="gemma").stream([UserMessage(content="q")])]
        assert "".join(e.delta for e in events if isinstance(e, ThinkingDeltaEvent)) == "The policy says 14 days."
        assert "".join(e.delta for e in events if isinstance(e, TextDeltaEvent)) == "Every 14 days."
