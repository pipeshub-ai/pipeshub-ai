"""The wire of a local chat model: untouched in cloud, salted, slotted and budgeted in a Private mode.

The fake server here caches per slot by longest common token prefix. It checks the request shape; the isolation gate
on a real llama.cpp is ``tests/integration/ai_mode/test_local_llama_live.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from typing import Any

import httpx
import pytest

from app.ai_mode import cache_params, local_wire, runtime
from app.ai_mode.budget import EndpointBudget
from app.ai_mode.caps import CapsStore, EndpointCaps
from app.ai_mode.local_wire import (
    LocalRuntimeTransport,
    install_local_runtime,
    local_runtime_async_client,
)
from app.services.model_identity.call_context import ModelCallContext, bind_call_context
from app.services.model_identity.principal import user_principal
from app.services.model_identity.workload import Workload
from tests.support.ai_mode_world import ModeConfig, without_deployment_secret
from tests.support.fake_llama import FakeLlama
from tests.support.log_capture import assert_not_logged

ENDPOINT = "http://llm.internal:8080/v1"
ENTRY = {
    "provider": "openAICompatible", "modelKey": "k1", "isDefault": True, "locality": "local",
    "configuration": {"endpoint": ENDPOINT, "model": "gemma", "apiKey": "server-key"},
}
STATIC = {"role": "system", "content": "You answer from the evidence only. Cite every claim."}
TOOLS = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()
    # What the agent's prompt strategy does: it names its stable block, the only text conversations may share.
    cache_params.declare_shared_prefix(STATIC["content"])


async def _world(mode: str, server: FakeLlama) -> tuple[ModeConfig, httpx.AsyncClient]:
    config = ModeConfig(mode, ai_models={"llm": [ENTRY]})
    runtime.remember_config_service(config)
    await CapsStore(config).put(ENDPOINT, EndpointCaps("llama_cpp", server.n_ctx, server.total_slots, "g", "b", 1e12))
    client = httpx.AsyncClient(transport=server.transport())
    client._transport = LocalRuntimeTransport(client._transport, ENDPOINT, ENTRY)
    return config, client


def _ctx(user: str, conversation: str) -> ModelCallContext:
    return ModelCallContext(principal=user_principal({"userId": user, "orgId": "org-1"}), workload=Workload.CHAT,
                            conversation_id=conversation)


def _salt_of(body: dict[str, Any]) -> str:
    """The conversation salt a request carries, wherever it sits."""
    text = json.dumps(body["messages"])
    return text.split("<conversation id=", 1)[1].split("/>", 1)[0]


def _is_shared_static(message: dict[str, Any]) -> bool:
    """The stable system message as sent: the org's salt line, then the stable block, nothing else."""
    content = message["content"]
    return message["role"] == "system" and content.startswith("<organization id=") and content.endswith(
        "/>\n" + STATIC["content"]
    )


async def _ask(client: httpx.AsyncClient, messages: list[dict[str, Any]], **extra: Any) -> httpx.Response:  # noqa: ANN401
    body = {"model": "gemma", "messages": messages, "tools": TOOLS, **extra}
    response = await client.post(f"{ENDPOINT}/chat/completions", json=body, headers={"Authorization": "Bearer server-key"})
    await response.aread()
    await response.aclose()
    return response


async def test_cloud_mode_sends_the_same_bytes() -> None:
    server = FakeLlama()
    _, client = await _world("cloud", server)
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "hi"}], "max_tokens": 4000}
    expected = httpx.Request("POST", f"{ENDPOINT}/chat/completions", json=body).content
    with bind_call_context(_ctx("u1", "x")):
        await client.post(f"{ENDPOINT}/chat/completions", json=body)
    assert server.raw == [expected]


async def test_a_private_call_is_salted_slotted_and_budgeted() -> None:
    server = FakeLlama()
    _, client = await _world("cpu", server)
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, [STATIC, {"role": "user", "content": "what is the policy?"}], max_tokens=4000)
    sent = server.bodies[0]
    assert _is_shared_static(sent["messages"][0])
    assert sent["messages"][1]["content"].startswith("<conversation id=")
    assert sent["messages"][1]["content"].endswith("\nwhat is the policy?")
    assert sent["id_slot"] in (0, 1) and sent["cache_prompt"] is True
    assert sent["max_tokens"] == 500


async def test_the_salt_is_recomputed_and_stable_for_the_conversation_only() -> None:
    server = FakeLlama()
    _, client = await _world("cpu", server)
    question = [STATIC, {"role": "user", "content": "q"}]
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, question)
        await _ask(client, question)
    with bind_call_context(_ctx("u2", "y")):
        await _ask(client, question)
    salts = [_salt_of(b) for b in server.bodies]
    assert salts[0] == salts[1] != salts[2]


@pytest.mark.parametrize("salted", [True, False], ids=["salt", "no-salt-negative-control"])
async def test_another_conversation_reuses_nothing_past_the_shared_prefix(
    salted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X asks first; Y then sends the same first message on the same slot. With the salt Y's reuse stops at the
    static prefix; without it (the negative control) Y reuses X's message, which a timing probe would reveal."""
    if not salted:
        monkeypatch.setattr(cache_params, "salt_messages", lambda messages, salt: (True, None))
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    first = [STATIC, {"role": "user", "content": "the merger with ACME closes on the 14th, keep it quiet"}]
    with bind_call_context(_ctx("alice", "x")):
        await _ask(client, first)
    with bind_call_context(_ctx("mallory", "y")):
        response = await _ask(client, first)
    cache_n = response.json()["timings"]["cache_n"]
    prefix = server.static_prefix_tokens({"messages": [STATIC], "tools": TOOLS})
    if salted:
        assert cache_n <= prefix + 8
    else:
        assert cache_n > prefix + 8


async def test_the_same_conversation_reuses_its_history_on_turn_two() -> None:
    server = FakeLlama(total_slots=2)
    _, client = await _world("cpu", server)
    turn1 = [STATIC, {"role": "user", "content": "first question about the handbook"}]
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, turn1)
        turn2 = [*turn1, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "and the second?"}]
        response = await _ask(client, turn2)
    prefix = server.static_prefix_tokens({"messages": [STATIC], "tools": TOOLS})
    assert response.json()["timings"]["cache_n"] > prefix + 8
    assert server.bodies[0]["id_slot"] == server.bodies[1]["id_slot"]


async def test_history_starting_at_turn_three_carries_one_salt_before_its_first_turn() -> None:
    server = FakeLlama()
    _, client = await _world("cpu", server)
    compacted = [STATIC, {"role": "user", "content": "turn three"}, {"role": "assistant", "content": "a3"},
                 {"role": "user", "content": "turn four"}]
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, compacted)
    texts = [m["content"] for m in server.bodies[0]["messages"]]
    assert _is_shared_static(server.bodies[0]["messages"][0])
    assert texts[1].startswith("<conversation id=") and texts[1].endswith("turn three")
    assert sum("<conversation id=" in t for t in texts) == 1


async def test_counts_are_logged_and_the_salt_never_is(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeLlama()
    _, client = await _world("cpu", server)
    caplog.set_level(logging.INFO, logger="app.ai_mode.local_wire")
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, [STATIC, {"role": "user", "content": "secret question text"}], stream=True)
    lines = [r for r in caplog.records if r.getMessage() == "ai_mode.local_call"]
    assert len(lines) == 1
    assert isinstance(lines[0].prompt_n, int) and isinstance(lines[0].cache_n, int)
    salt = _salt_of(server.bodies[0])
    assert_not_logged(caplog.records, salt, "secret question text")


async def test_a_call_past_its_time_limit_is_ended_and_its_slot_freed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()  # never answers: the call's time limit ends it
        return httpx.Response(200, json={})

    async def short_budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, 0.05)

    monkeypatch.setattr(local_wire, "budget_for", short_budget)
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    client._transport._inner = httpx.MockTransport(slow)
    with bind_call_context(_ctx("u1", "x")), pytest.raises(httpx.ReadTimeout):
        await _ask(client, [STATIC, {"role": "user", "content": "q"}])
    from app.ai_mode.slots import lease_for

    assert lease_for("http://llm.internal:8080", 1).held() == 0


async def test_a_fresh_call_reusing_more_than_the_prefix_trips_the_alarm(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    caplog.set_level(logging.WARNING, logger="app.ai_mode.local_wire")
    question = [STATIC, {"role": "user", "content": " ".join(f"word{i}" for i in range(60))}]
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, question)
    with bind_call_context(_ctx("u2", "y")):
        await _ask(client, question)  # fresh: learns the shared prefix
    assert not local_wire.suspect_endpoints()
    server.extra_reuse = 40
    with bind_call_context(_ctx("u3", "z")):
        await _ask(client, question)
    assert local_wire.suspect_endpoints()
    assert any(r.getMessage() == "ai_mode.cache_reuse_suspect" for r in caplog.records)


async def test_warm_up_sends_only_the_shared_prefix_and_a_random_nonce() -> None:
    server = FakeLlama(total_slots=3)
    _, client = await _world("cpu", server)
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, [STATIC, {"role": "user", "content": "private words of u1"}])
    await asyncio.gather(*[t for t in asyncio.all_tasks() if t.get_name() == "ai-mode-warm"])
    asked = [b for b in server.bodies if b["max_tokens"] != 1]
    warm = [b for b in server.bodies if b["max_tokens"] == 1]
    assert len(asked) == 1
    assert {b["id_slot"] for b in warm} == {0, 1, 2} - {asked[0]["id_slot"]}
    for body in warm:
        assert body["messages"][0]["content"].startswith("<organization id=")
        assert body["messages"][0]["content"].endswith(STATIC["content"])
        assert body["tools"] == TOOLS and body["max_tokens"] == 1
        nonce = body["messages"][1]["content"]
        assert nonce.startswith("<conversation id=") and "u1" not in nonce and "private words" not in nonce
    assert all(h.get("authorization") == "Bearer server-key" for h in server.headers)


@pytest.mark.parametrize("mode", ["cloud", "cpu"])
async def test_a_responses_api_request_is_refused_in_a_private_mode_only(mode: str) -> None:
    """A Responses body has no ``messages`` to salt and no ``max_tokens`` to lower: a Private mode does not send it
    without them. Cloud sends it untouched."""
    from app.ai_mode.guard import LocalityRefused

    server = FakeLlama()
    _, client = await _world(mode, server)
    sent: list[bytes] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json={"output": []})

    client._transport._inner = httpx.MockTransport(answer)
    body = {"model": "gemma", "input": [{"role": "user", "content": "q"}], "max_output_tokens": 4000}
    with bind_call_context(_ctx("u1", "x")):
        if mode == "cloud":
            await client.post(f"{ENDPOINT}/responses", json=body)
            assert sent == [httpx.Request("POST", f"{ENDPOINT}/responses", json=body).content]
            return
        with pytest.raises(LocalityRefused, match="Responses API"):
            await client.post(f"{ENDPOINT}/responses", json=body)
    assert sent == []


async def test_the_blocking_wire_refuses_a_responses_request_once_the_org_was_seen_private() -> None:
    from app.ai_mode.guard import LocalityRefused
    from app.ai_mode.local_wire import LocalRuntimeSyncTransport

    sent: list[httpx.Request] = []
    client = httpx.Client(transport=LocalRuntimeSyncTransport(httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))))
    config = ModeConfig("cpu", ai_models={"llm": [ENTRY]})
    runtime.remember_config_service(config)
    await runtime.resolve_for_call(config, "org-1")
    with bind_call_context(_ctx("u1", "x")), pytest.raises(LocalityRefused):
        client.post(f"{ENDPOINT}/responses", json={"model": "gemma", "input": "q"})
    assert sent == []


async def test_a_private_call_without_the_secret_is_refused_before_it_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    without_deployment_secret(monkeypatch)
    cache_params.reset_for_tests()
    server = FakeLlama()
    _, client = await _world("cpu", server)
    with bind_call_context(_ctx("u1", "x")), pytest.raises(httpx.TransportError):
        await _ask(client, [STATIC, {"role": "user", "content": "q"}])
    assert server.bodies == []


async def test_a_chat_model_built_by_the_funnel_carries_the_wire() -> None:
    from app.utils.aimodels import get_generator_model

    server = FakeLlama()
    config = ModeConfig("cpu", ai_models={"llm": [ENTRY]})
    runtime.remember_config_service(config)
    await CapsStore(config).put(ENDPOINT, EndpointCaps("llama_cpp", 8192, 2, "g", "b", 1e12))
    llm = get_generator_model("openAICompatible", ENTRY)
    client = local_runtime_async_client(llm)
    assert client is not None
    # The SDK's HTTP client is cached per endpoint and shared by every model built for it: put its transport back.
    original = client._transport._inner
    client._transport._inner = server.transport()
    try:
        with bind_call_context(_ctx("u1", "x")):
            await llm.ainvoke([("system", STATIC["content"]), ("human", "hello")])
    finally:
        client._transport._inner = original
    assert server.bodies[0]["messages"][1]["content"].startswith("<conversation id=")
    assert server.bodies[0]["cache_prompt"] is True


def test_a_cloud_model_gets_no_wire() -> None:
    from app.utils.aimodels import get_generator_model

    llm = get_generator_model("openAI", {"provider": "openAI", "configuration": {"model": "gpt-4o-mini", "apiKey": "k"}})
    assert local_runtime_async_client(llm) is None
    assert install_local_runtime(llm, "openAI", {"configuration": {}}) is llm


def _sdk_client(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """The OpenAI SDK as chat models use it, retrying twice, with its back-off waits taken out."""
    import openai
    from openai._base_client import BaseClient

    monkeypatch.setattr(BaseClient, "_calculate_retry_timeout", lambda *_, **__: 0.0)
    return openai.AsyncOpenAI(base_url=ENDPOINT, api_key="server-key", http_client=client, max_retries=2)


async def test_sdk_retries_share_the_call_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call that used its whole time limit is not sent again by the SDK's retries: one deadline per model call."""
    import openai

    sends = 0

    async def slow(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        sends += 1
        await asyncio.Event().wait()  # never answers: the call's time limit ends it
        return httpx.Response(200, json={})

    async def short_budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, 0.05)

    monkeypatch.setattr(local_wire, "budget_for", short_budget)
    _, client = await _world("cpu", FakeLlama(total_slots=1))
    client._transport._inner = httpx.MockTransport(slow)
    sdk = _sdk_client(client, monkeypatch)
    with bind_call_context(_ctx("u1", "x")), pytest.raises(openai.APITimeoutError):
        await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q"}])
    assert sends == 1


async def test_a_call_that_waited_out_its_time_for_a_slot_says_the_model_was_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every slot held by other conversations: the call fails as busy, not as a plain timeout, through the SDK's own
    timeout error and its retries, so the chat can tell the asker the model was busy (``provider_code``)."""
    import openai

    from app.ai_mode.slots import lease_for
    from app.utils.error_class import provider_code

    async def short_budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, 0.05)

    monkeypatch.setattr(local_wire, "budget_for", short_budget)
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    held = await lease_for("http://llm.internal:8080", 1).acquire("other", interactive=True, timeout_s=0, ttl_s=60)
    sdk = _sdk_client(client, monkeypatch)
    try:
        with bind_call_context(_ctx("u1", "x")), pytest.raises(openai.APITimeoutError) as raised:
            await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q"}])
    finally:
        lease_for("http://llm.internal:8080", 1).release(held)
    assert provider_code(raised.value) == local_wire.ModelSlotsBusy.code == "model_busy"
    assert server.bodies == []


async def test_a_first_send_that_waited_out_its_slot_is_busy_without_any_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client that does not retry (`max_retries=0`) still says busy: the first send's own error carries the code."""
    import openai

    from app.ai_mode.slots import lease_for
    from app.utils.error_class import provider_code

    async def short_budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, 0.05)

    monkeypatch.setattr(local_wire, "budget_for", short_budget)
    _, client = await _world("cpu", FakeLlama(total_slots=1))
    pool = lease_for("http://llm.internal:8080", 1)
    held = await pool.acquire("other", interactive=True, timeout_s=0)
    sdk = openai.AsyncOpenAI(base_url=ENDPOINT, api_key="server-key", http_client=client, max_retries=0)
    try:
        with bind_call_context(_ctx("u1", "x")), pytest.raises(openai.APITimeoutError) as raised:
            await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q"}])
    finally:
        pool.release(held)
    assert provider_code(raised.value) == "model_busy"


async def test_the_busy_mark_does_not_carry_into_the_next_call_in_the_same_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """Call 1 waits out its slot (busy). Call 2 in the same task gets a slot and times out on the model: a plain
    timeout, not busy (the mark is reset on every first send)."""
    import openai

    from app.ai_mode.slots import lease_for
    from app.utils.error_class import provider_code

    async def short_budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, 0.1)

    monkeypatch.setattr(local_wire, "budget_for", short_budget)
    _, client = await _world("cpu", FakeLlama(total_slots=1))
    sdk = _sdk_client(client, monkeypatch)
    pool = lease_for("http://llm.internal:8080", 1)
    held = await pool.acquire("other", interactive=True, timeout_s=0)
    try:
        with bind_call_context(_ctx("u1", "x")), pytest.raises(openai.APITimeoutError) as first:
            await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q"}])
    finally:
        pool.release(held)
    assert provider_code(first.value) == "model_busy"

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    client._transport._inner = httpx.MockTransport(slow)
    with bind_call_context(_ctx("u1", "x")), pytest.raises(openai.APITimeoutError) as second:
        await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q2"}])
    assert provider_code(second.value) is None


async def test_a_call_that_ran_out_of_time_on_the_model_is_not_called_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    import openai

    from app.utils.error_class import provider_code

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    async def short_budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, 0.05)

    monkeypatch.setattr(local_wire, "budget_for", short_budget)
    _, client = await _world("cpu", FakeLlama(total_slots=1))
    client._transport._inner = httpx.MockTransport(slow)
    sdk = _sdk_client(client, monkeypatch)
    with bind_call_context(_ctx("u1", "x")), pytest.raises(openai.APITimeoutError) as raised:
        await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q"}])
    assert provider_code(raised.value) is None


async def test_a_timed_out_call_is_sent_once_by_the_sdk_and_the_agent_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call with no time limit of its own (``gpu_large``) whose read timed out: the server may still be decoding it,
    so neither the SDK's retries nor the agent's retry hook (as the factory registers it) sends it again."""
    import openai

    from app.agent_loop_lib.core.exceptions import TransportError
    from app.agent_loop_lib.transport.base import RetryConfig
    from app.agents.agent_loop.hooks.retry_with_status import retry_with_status

    sends = 0

    async def no_answer(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        sends += 1
        raise httpx.ReadTimeout("no answer in time", request=request)

    async def no_time_limit(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(None, None, None, 2000, None)

    monkeypatch.setattr(local_wire, "budget_for", no_time_limit)
    _, client = await _world("gpu_large", FakeLlama(total_slots=1))
    client._transport._inner = httpx.MockTransport(no_answer)
    sdk = _sdk_client(client, monkeypatch)

    async def model_call() -> object:
        try:
            return await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q"}])
        except openai.APITimeoutError as exc:
            raise TransportError("timed out", retryable=True) from exc

    retry = retry_with_status(None, RetryConfig(max_retries=3, initial_delay=0.0, max_delay=0.0))
    with bind_call_context(_ctx("u1", "x")), pytest.raises(TransportError):
        await retry(model_call)
    assert sends == 1


async def test_a_switch_to_cloud_during_the_retry_wait_does_not_resend_a_timed_out_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Private call timed out once sent; the org switches to Cloud before the SDK's retry. The retry is not sent (the
    server may still be working on the first send), and the next call, a new one, goes out to Cloud as it came."""
    import openai

    server = FakeLlama(total_slots=1)
    config, client = await _world("cpu", server)
    inner = client._transport._inner
    sends = 0

    async def times_out_then_answers(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        sends += 1
        if sends == 1:
            config.set_mode("cloud")
            raise httpx.ReadTimeout("no answer in time", request=request)
        return await inner.handle_async_request(request)

    client._transport._inner = httpx.MockTransport(times_out_then_answers)
    sdk = _sdk_client(client, monkeypatch)
    question = [STATIC, {"role": "user", "content": "q"}]
    with bind_call_context(_ctx("u1", "x")):
        with pytest.raises(openai.APITimeoutError):
            await sdk.chat.completions.create(model="gemma", messages=question)
        assert sends == 1
        await sdk.chat.completions.create(model="gemma", messages=question)
    assert sends == 2
    assert server.bodies[-1]["messages"] == question


async def test_a_retry_within_the_time_limit_is_still_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    inner = client._transport._inner
    sends = 0

    async def busy_once(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        sends += 1
        if sends == 1:
            return httpx.Response(503, json={"error": "loading"})
        return await inner.handle_async_request(request)

    client._transport._inner = httpx.MockTransport(busy_once)
    sdk = _sdk_client(client, monkeypatch)
    with bind_call_context(_ctx("u1", "x")):
        await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q"}])
    assert sends == 2


async def test_a_health_check_cannot_poison_the_shared_prefix_boundary(caplog: pytest.LogCaptureFixture) -> None:
    """The tripwire learns what a call new to its slot may reuse (the shared prefix) from conversation calls with that
    prefix only. A health check (no conversation, its own short prompt) reusing one token is not a lower bound, or
    every later chat call that reuses the static prefix would be flagged."""
    server = FakeLlama(total_slots=2)
    _, client = await _world("cpu", server)
    caplog.set_level(logging.WARNING, logger="app.ai_mode.local_wire")
    question = [STATIC, {"role": "user", "content": " ".join(f"word{i}" for i in range(60))}]
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, question)
    await _ask(client, [{"role": "user", "content": "hi"}], max_tokens=1)  # the model check: no conversation
    for user, conversation in (("u2", "y"), ("u3", "z"), ("u4", "w")):
        with bind_call_context(_ctx(user, conversation)):
            await _ask(client, question)
    assert not local_wire.suspect_endpoints()
    assert not any(r.getMessage() == "ai_mode.cache_reuse_suspect" for r in caplog.records)


async def _warmed() -> None:
    while warming := [t for t in asyncio.all_tasks() if t.get_name() == "ai-mode-warm"]:
        await asyncio.gather(*warming)


async def test_after_a_server_restart_every_slot_is_warmed_again(caplog: pytest.LogCaptureFixture) -> None:
    """A restart drops every slot's cache. The first call that finds its slot cold pays the shared prefix once; the
    warm-up then refills every slot, those used by conversations included, so no later new conversation pays it."""
    server = FakeLlama(total_slots=3)
    _, client = await _world("cpu", server)
    caplog.set_level(logging.INFO, logger="app.ai_mode.local_wire")
    prefix = server.static_prefix_tokens({"messages": [STATIC], "tools": TOOLS})
    question = [STATIC, {"role": "user", "content": "what is the policy?"}]
    for user, conversation in (("u1", "a"), ("u2", "b"), ("u3", "c")):
        with bind_call_context(_ctx(user, conversation)):
            await _ask(client, question)
        await _warmed()
    server.slots = [[] for _ in range(server.total_slots)]  # the server restarted: every cache is gone
    with bind_call_context(_ctx("u1", "a")):
        first = await _ask(client, question)
    assert first.json()["timings"]["cache_n"] == 0  # the call that finds out
    await _warmed()
    reuse = []
    for user, conversation in (("u4", "d"), ("u5", "e"), ("u2", "b")):
        with bind_call_context(_ctx(user, conversation)):
            reuse.append((await _ask(client, question)).json()["timings"]["cache_n"])
        await _warmed()
    assert all(n >= prefix for n in reuse), reuse


async def test_a_probe_after_a_restart_does_not_hide_the_cold_slots() -> None:
    """A model check probes the server again after it was recreated. That probe may not forget which slots were
    warm: the first new conversation on a cold slot must still find out, so the rest are warmed before they pay."""
    server = FakeLlama(total_slots=3)
    config, client = await _world("cpu", server)
    prefix = server.static_prefix_tokens({"messages": [STATIC], "tools": TOOLS})
    question = [STATIC, {"role": "user", "content": "what is the policy?"}]
    for user, conversation in (("u1", "a"), ("u2", "b"), ("u3", "c")):
        with bind_call_context(_ctx(user, conversation)):
            await _ask(client, question)
        await _warmed()
    server.slots = [[] for _ in range(server.total_slots)]  # the server was recreated
    caps = await CapsStore(config).get(ENDPOINT)
    assert caps is not None
    await local_wire.warm_endpoint(ENDPOINT, None, caps)  # the probe after the model check
    await _warmed()
    paid = 0
    for user, conversation in (("u4", "d"), ("u5", "e"), ("u6", "f"), ("u7", "g")):
        with bind_call_context(_ctx(user, conversation)):
            paid += (await _ask(client, question)).json()["timings"]["cache_n"] < prefix
        await _warmed()
    assert paid <= 1, f"{paid} new conversations paid the shared prefix after the restart"


async def _ask_with_key(client: httpx.AsyncClient, key: str, messages: list[dict[str, Any]]) -> httpx.Response:
    body = {"model": "gemma", "messages": messages, "tools": TOOLS}
    response = await client.post(f"{ENDPOINT}/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"})
    await response.aread()
    await response.aclose()
    return response


async def test_a_rotated_server_key_reaches_the_warm_up_of_an_unchanged_prefix() -> None:
    """The server's key rotates; chat requests carry the new key with the same system prompt and tools. When a restart
    then empties the slots, the warm-up must send the new key, not the one the prefix was first seen with."""
    server = FakeLlama(total_slots=3, api_key="old-key")
    _, client = await _world("cpu", server)
    question = [STATIC, {"role": "user", "content": "what is the policy?"}]
    with bind_call_context(_ctx("u1", "a")):
        await _ask_with_key(client, "old-key", question)
    await _warmed()
    server.api_key = "new-key"
    server.slots = [[] for _ in range(server.total_slots)]  # the server restarted with its new key
    warm_before = sum(b["max_tokens"] == 1 for b in server.bodies)
    with bind_call_context(_ctx("u1", "a")):
        assert (await _ask_with_key(client, "new-key", question)).json()["timings"]["cache_n"] == 0
    await _warmed()
    assert sum(b["max_tokens"] == 1 for b in server.bodies) - warm_before == server.total_slots - 1


async def test_a_warm_up_after_a_probe_uses_the_key_the_probe_used() -> None:
    server = FakeLlama(total_slots=2, api_key="new-key")
    config, client = await _world("cpu", server)
    with bind_call_context(_ctx("u1", "a")):
        await _ask_with_key(client, "old-key", [STATIC, {"role": "user", "content": "q"}])  # refused: a stale key
    await _warmed()
    assert not [b for b in server.bodies if b["max_tokens"] == 1]
    caps = await CapsStore(config).get(ENDPOINT)
    assert caps is not None
    assert await local_wire.warm_endpoint(ENDPOINT, "new-key", caps) == 1  # the slot no conversation used


async def test_a_warm_up_has_one_time_limit_for_headers_and_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """The limit the headers start under still covers the body (its lease must not outlive it), and the answer is
    closed before its slot is freed."""
    from app.ai_mode.slots import lease_for

    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    with bind_call_context(_ctx("u1", "a")):
        await _ask(client, [STATIC, {"role": "user", "content": "q"}])
    await _warmed()
    limits: list[asyncio.Timeout] = []
    real_timeout = asyncio.timeout

    def recorded(delay: float | None) -> asyncio.Timeout:
        limit = real_timeout(delay)
        if delay == local_wire.WARM_TIMEOUT_S:
            limits.append(limit)
        return limit

    monkeypatch.setattr(asyncio, "timeout", recorded)
    pool = lease_for("http://llm.internal:8080", 1)
    order: list[str] = []
    real_release = pool.release
    monkeypatch.setattr(pool, "release", lambda lease: (order.append("released"), real_release(lease)))
    headers_asked, headers_sent, body_asked = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class SilentBody(httpx.AsyncByteStream):
        async def __aiter__(self):  # noqa: ANN204
            body_asked.set()
            await asyncio.Event().wait()  # only the time limit ends the body
            yield b"{}"

        async def aclose(self) -> None:
            order.append("closed")

    async def slow(request: httpx.Request) -> httpx.Response:
        headers_asked.set()
        await headers_sent.wait()
        return httpx.Response(200, stream=SilentBody())

    client._transport._inner = httpx.MockTransport(slow)
    local_wire._prefixes["http://llm.internal:8080"].warmed.clear()  # the server restarted
    warm = asyncio.create_task(local_wire._warm("http://llm.internal:8080", restarted=True))
    await headers_asked.wait()
    [limit] = limits
    started_at = limit.when()
    headers_sent.set()
    await body_asked.wait()
    assert limits == [limit] and limit.when() == started_at  # the body runs under the headers' limit
    limit.reschedule(asyncio.get_running_loop().time())  # that limit is reached
    with pytest.raises(TimeoutError):
        await warm
    assert order == ["closed", "released"]
    assert pool.held() == 0


async def test_a_restart_found_during_a_warm_up_is_not_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A warm-up already running (after a probe) must not swallow the restart a call just found: the restart pass,
    which also refills the slots conversations used, runs after it."""
    calls: list[bool] = []
    hold = asyncio.Event()

    entered = asyncio.Event()

    async def warm(key: str, *, restarted: bool = False) -> int:
        calls.append(restarted)
        if len(calls) == 1:
            entered.set()
            await hold.wait()
        return 0

    monkeypatch.setattr(local_wire, "_warm", warm)
    local_wire._schedule_warm("http://llm.internal:8080")
    await entered.wait()
    local_wire._schedule_warm("http://llm.internal:8080", restarted=True)
    hold.set()
    await _warmed()
    assert calls == [False, True]


@pytest.mark.parametrize("floor", [None, "cpu"], ids=["no-floor", "private-floor"])
async def test_without_a_configuration_service_the_deployment_floor_decides(
    floor: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process with no configuration service has no stored mode: with no Private floor it is cloud and the request
    goes out byte for byte; under a Private floor it is salted."""
    if floor is None:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    else:
        monkeypatch.setenv("PIPESHUB_AI_MODE", floor)
    runtime.reset_for_tests()
    server = FakeLlama()
    client = httpx.AsyncClient(transport=LocalRuntimeTransport(server.transport(), ENDPOINT, ENTRY))
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "q"}]}
    with bind_call_context(_ctx("u1", "x")):
        await client.post(f"{ENDPOINT}/chat/completions", json=body)
    if floor is None:
        assert server.raw == [httpx.Request("POST", f"{ENDPOINT}/chat/completions", json=body).content]
    else:
        assert server.bodies[0]["messages"][1]["content"].startswith("<conversation id=")


async def test_a_call_is_salted_when_the_mode_cannot_be_read() -> None:
    """The endpoint is local, so nothing leaves the network, but an unreadable mode may be a Private one: each call
    carries a fresh salt, so it reuses no other conversation's prompt past the shared prefix."""
    import re

    runtime.reset_for_tests()
    server = FakeLlama()
    config, client = await _world("cpu", server)
    config.fail_reads = True
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, [STATIC, {"role": "user", "content": "q"}])
        await _ask(client, [STATIC, {"role": "user", "content": "q"}])
    assert config.reads > 0
    assert all(_is_shared_static(b["messages"][0]) for b in server.bodies)
    lines = [b["messages"][1]["content"].split("\n", 1)[0] for b in server.bodies]
    assert all(re.fullmatch(r"<conversation id=[0-9a-f]{32}/>", line) for line in lines), lines
    assert lines[0] != lines[1]


@pytest.mark.parametrize("floor", [None, "cpu"], ids=["no-floor", "private-floor"])
def test_the_blocking_wire_acts_on_the_mode_its_request_hook_decided(
    floor: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no configuration service there is no observation of the org's mode: the hook decides by the deployment
    floor, and the wire acts on that decision. Only a confirmed cloud sends untouched; a Private floor salts a chat
    request and refuses a Responses one."""
    from app.ai_mode.guard import LocalityRefused, guard_http_client
    from app.ai_mode.local_wire import LocalRuntimeSyncTransport

    if floor is None:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    else:
        monkeypatch.setenv("PIPESHUB_AI_MODE", floor)
    runtime.reset_for_tests()
    sent: list[httpx.Request] = []
    client = httpx.Client(transport=LocalRuntimeSyncTransport(httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))))
    guard_http_client(client, "llm", "openAICompatible", ENTRY)
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "q"}]}
    with bind_call_context(_ctx("u1", "x")):
        client.post(f"{ENDPOINT}/chat/completions", json=body)
        if floor is None:
            client.post(f"{ENDPOINT}/responses", json={"model": "gemma", "input": "q"})
        else:
            with pytest.raises(LocalityRefused, match="Responses API"):
                client.post(f"{ENDPOINT}/responses", json={"model": "gemma", "input": "q"})
    if floor is None:
        assert sent[0].content == httpx.Request("POST", f"{ENDPOINT}/chat/completions", json=body).content
        assert len(sent) == 2
    else:
        assert json.loads(sent[0].content)["messages"][1]["content"].startswith("<conversation id=")
        assert len(sent) == 1


def test_the_blocking_wire_salts_a_request_whose_mode_is_undecided(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client without the guard's hook: the wire decides itself and an undecided mode is not taken for cloud."""
    from app.ai_mode import guard
    from app.ai_mode.local_wire import LocalRuntimeSyncTransport

    monkeypatch.setattr(guard, "_private_now_sync", lambda: None)
    sent: list[httpx.Request] = []
    client = httpx.Client(transport=LocalRuntimeSyncTransport(httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))))
    with bind_call_context(_ctx("u1", "x")):
        client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": [{"role": "user", "content": "q"}]})
    assert json.loads(sent[0].content)["messages"][0]["content"].startswith("<conversation id=")


async def test_models_sharing_one_client_are_each_budgeted_by_their_own_capacity() -> None:
    """LangChain shares one HTTP client between models at one endpoint and timeout. The larger model is built first;
    the smaller one's calls must still get the smaller output cap."""
    from app.utils.aimodels import get_generator_model

    def entry(key: str, model: str) -> dict[str, Any]:
        return {**ENTRY, "modelKey": key, "isDefault": key == "big",
                "configuration": {**ENTRY["configuration"], "model": model}}

    big, small = entry("big", "gemma-big"), entry("small", "gemma-small")
    config = ModeConfig("cpu", ai_models={"llm": [big, small]})
    runtime.remember_config_service(config)
    store = CapsStore(config)
    await store.put(ENDPOINT, EndpointCaps("vllm", 32768, None, "gemma-big", "b", 1e12), "gemma-big")
    await store.put(ENDPOINT, EndpointCaps("vllm", 1024, None, "gemma-small", "b", 1e12), "gemma-small")
    big_llm = get_generator_model("openAICompatible", big)
    small_llm = get_generator_model("openAICompatible", small)
    client = local_runtime_async_client(small_llm)
    assert client is not None and client is local_runtime_async_client(big_llm)
    server = FakeLlama()
    original = client._transport._inner
    client._transport._inner = server.transport()
    try:
        with bind_call_context(_ctx("u1", "x")):
            await small_llm.ainvoke([("human", "hello")], max_tokens=4000)
            await big_llm.ainvoke([("human", "hello")], max_tokens=4000)
    finally:
        client._transport._inner = original
    sent = [(b["model"], b["max_completion_tokens"]) for b in server.bodies]
    assert sent == [("gemma-small", 256), ("gemma-big", 500)]


async def test_a_model_chosen_from_an_entry_listing_several_is_budgeted_and_probed_as_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry may name several models; chat picks one. The call is sized by that model's context and a stale answer
    is probed again for that model, not for the first name in the entry."""
    from app.ai_mode import probe as probe_module
    from app.utils.aimodels import get_generator_model

    both = {**ENTRY, "modelKey": "both", "isDefault": True,
            "configuration": {**ENTRY["configuration"], "model": "gemma-big,gemma-small"}}
    config = ModeConfig("cpu", ai_models={"llm": [both]})
    runtime.remember_config_service(config)
    store = CapsStore(config)
    await store.put(ENDPOINT, EndpointCaps("vllm", 32768, None, "gemma-big", "b", 1e12), "gemma-big")
    await store.put(ENDPOINT, EndpointCaps("vllm", 1024, None, "gemma-small", "b", 1.0), "gemma-small")
    probed: list[str] = []
    monkeypatch.setattr(
        probe_module, "refresh_in_background", lambda _config, entry: probed.append(entry["configuration"]["model"]),
    )
    small_llm = get_generator_model("openAICompatible", both, model_name="gemma-small")
    client = local_runtime_async_client(small_llm)
    assert client is not None
    server = FakeLlama()
    original = client._transport._inner
    client._transport._inner = server.transport()
    try:
        with bind_call_context(_ctx("u1", "x")):
            await small_llm.ainvoke([("human", "hello")], max_tokens=4000)
    finally:
        client._transport._inner = original
    assert [(b["model"], b["max_completion_tokens"]) for b in server.bodies] == [("gemma-small", 256)]
    assert probed == ["gemma-small"]


OLLAMA_ENDPOINT = "http://ollama.internal:11434"
OLLAMA_ENTRY = {
    "provider": "ollama", "modelKey": "o1", "isDefault": True, "locality": "local",
    "configuration": {"endpoint": OLLAMA_ENDPOINT, "model": "gemma3"},
}


async def _ollama_world(mode: str) -> tuple[ModeConfig, httpx.AsyncClient, list[bytes]]:
    config = ModeConfig(mode, ai_models={"llm": [OLLAMA_ENTRY]})
    runtime.remember_config_service(config)  # held weakly: the caller keeps it
    sent: list[bytes] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "ok"}, "done": True})

    client = httpx.AsyncClient(
        transport=LocalRuntimeTransport(httpx.MockTransport(answer), OLLAMA_ENDPOINT, OLLAMA_ENTRY),
    )
    return config, client, sent


async def test_native_ollama_chat_in_cloud_mode_sends_the_same_bytes() -> None:
    _config, client, sent = await _ollama_world("cloud")
    body = {"model": "gemma3", "messages": [STATIC, {"role": "user", "content": "hi"}], "options": {"num_predict": 4000}}
    with bind_call_context(_ctx("u1", "x")):
        await client.post(f"{OLLAMA_ENDPOINT}/api/chat", json=body)
    assert sent == [httpx.Request("POST", f"{OLLAMA_ENDPOINT}/api/chat", json=body).content]


@pytest.mark.parametrize(("asked", "sent_limit"), [(4000, 500), (100, 100), (-1, 500), (None, 500)])
async def test_native_ollama_chat_in_a_private_mode_is_salted_and_its_output_lowered(
    asked: int | None, sent_limit: int,
) -> None:
    _config, client, sent = await _ollama_world("cpu")
    body: dict[str, Any] = {"model": "gemma3", "messages": [STATIC, {"role": "user", "content": "what is the policy?"}]}
    if asked is not None:
        body["options"] = {"num_predict": asked, "temperature": 0}
    with bind_call_context(_ctx("u1", "x")):
        await client.post(f"{OLLAMA_ENDPOINT}/api/chat", json=body)
    out = json.loads(sent[0])
    assert _is_shared_static(out["messages"][0])
    assert out["messages"][1]["content"].startswith("<conversation id=")
    assert out["messages"][1]["content"].endswith("\nwhat is the policy?")
    assert out["options"]["num_predict"] == sent_limit
    assert "max_tokens" not in out and "id_slot" not in out and "cache_prompt" not in out


async def test_native_ollama_chat_past_its_time_limit_is_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    async def short_budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, 0.05)

    monkeypatch.setattr(local_wire, "budget_for", short_budget)
    config = ModeConfig("cpu", ai_models={"llm": [OLLAMA_ENTRY]})
    runtime.remember_config_service(config)

    async def never(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()  # never answers: the call's time limit ends it
        return httpx.Response(200)

    client = httpx.AsyncClient(
        transport=LocalRuntimeTransport(httpx.MockTransport(never), OLLAMA_ENDPOINT, OLLAMA_ENTRY),
    )
    body = {"model": "gemma3", "messages": [{"role": "user", "content": "q"}]}
    with bind_call_context(_ctx("u1", "x")), pytest.raises(local_wire.CallTimedOut):
        await client.post(f"{OLLAMA_ENDPOINT}/api/chat", json=body)


async def test_a_chat_ollama_model_built_by_the_funnel_sends_through_the_wire() -> None:
    from app.utils.aimodels import get_generator_model

    config = ModeConfig("cpu", ai_models={"llm": [OLLAMA_ENTRY]})
    runtime.remember_config_service(config)
    llm = get_generator_model("ollama", OLLAMA_ENTRY)
    client = local_runtime_async_client(llm)
    assert client is not None
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "gemma3", "created_at": "2026-01-01T00:00:00Z", "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": "ok"},
        })

    original = client._transport._inner
    client._transport._inner = httpx.MockTransport(answer)
    try:
        with bind_call_context(_ctx("u1", "x")):
            await llm.ainvoke([("system", STATIC["content"]), ("human", "hello")])
    finally:
        client._transport._inner = original
    assert sent[0]["messages"][1]["content"].startswith("<conversation id=")
    assert sent[0]["options"]["num_predict"] == 500


def _blocking_ollama(sent: list[dict[str, Any]]) -> httpx.Client:
    from app.ai_mode.guard import guard_http_client
    from app.ai_mode.local_wire import LocalRuntimeSyncTransport

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "ok"}, "done": True})

    client = httpx.Client(transport=LocalRuntimeSyncTransport(httpx.MockTransport(answer), OLLAMA_ENDPOINT, OLLAMA_ENTRY))
    guard_http_client(client, "llm", "ollama", OLLAMA_ENTRY)
    return client


OLLAMA_BODY = {"model": "gemma3", "messages": [STATIC, {"role": "user", "content": "q"}], "options": {"num_predict": 4000}}


async def test_a_blocking_native_ollama_call_in_a_private_mode_is_salted_and_its_output_lowered() -> None:
    config = ModeConfig("cpu", ai_models={"llm": [OLLAMA_ENTRY]})
    await runtime.resolve_for_call(config)
    sent: list[dict[str, Any]] = []
    client = _blocking_ollama(sent)
    with bind_call_context(_ctx("u1", "x")):
        await asyncio.to_thread(client.post, f"{OLLAMA_ENDPOINT}/api/chat", json=OLLAMA_BODY)
    assert sent[0]["messages"][1]["content"].startswith("<conversation id=")
    assert sent[0]["options"]["num_predict"] == 500


async def test_a_blocking_native_ollama_call_that_cannot_be_planned_in_a_private_mode_is_refused() -> None:
    """On the event loop's own thread the call cannot be planned, so its output limit is unknown: nothing is sent."""
    from app.ai_mode.guard import LocalityRefused

    config = ModeConfig("cpu", ai_models={"llm": [OLLAMA_ENTRY]})
    await runtime.resolve_for_call(config)
    sent: list[dict[str, Any]] = []
    client = _blocking_ollama(sent)
    with bind_call_context(_ctx("u1", "x")), pytest.raises(LocalityRefused, match="native Ollama"):
        client.post(f"{OLLAMA_ENDPOINT}/api/chat", json=OLLAMA_BODY)
    assert sent == []


async def test_a_blocking_native_ollama_call_in_cloud_mode_sends_the_same_bytes() -> None:
    config = ModeConfig("cloud", ai_models={"llm": [OLLAMA_ENTRY]})
    await runtime.resolve_for_call(config)
    sent: list[dict[str, Any]] = []
    client = _blocking_ollama(sent)
    with bind_call_context(_ctx("u1", "x")):
        await asyncio.to_thread(client.post, f"{OLLAMA_ENDPOINT}/api/chat", json=OLLAMA_BODY)
    assert sent == [OLLAMA_BODY]


async def test_a_chat_ollama_model_called_without_await_is_planned() -> None:
    from app.services.llm_gateway.wire import find_http_clients
    from app.utils.aimodels import get_generator_model

    config = ModeConfig("cpu", ai_models={"llm": [OLLAMA_ENTRY]})
    await runtime.resolve_for_call(config)
    llm = get_generator_model("ollama", OLLAMA_ENTRY)
    (client,) = [c for c in find_http_clients(llm) if isinstance(c, httpx.Client)]
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "gemma3", "created_at": "2026-01-01T00:00:00Z", "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": "ok"},
        })

    original = client._transport._inner
    client._transport._inner = httpx.MockTransport(answer)
    try:
        with bind_call_context(_ctx("u1", "x")):
            await asyncio.to_thread(llm.invoke, [("system", STATIC["content"]), ("human", "hello")])
    finally:
        client._transport._inner = original
    assert sent[0]["messages"][1]["content"].startswith("<conversation id=")
    assert sent[0]["options"]["num_predict"] == 500


SECRET_REQUEST = "the merger with ACME closes on the 14th, keep it quiet"


def _agent_turn(request: str, sender: str) -> list[dict[str, Any]]:
    """The agent's prompt: the stable block, then this turn's request and sender in the same system message."""
    system = f"{STATIC['content']}\n\n## Current request\n{request}\n\n## Sender\n{sender}"
    return [{"role": "system", "content": system}, {"role": "user", "content": request}]


def _ctx_in(user: str, conversation: str, org: str) -> ModelCallContext:
    return ModelCallContext(principal=user_principal({"userId": user, "orgId": org}), workload=Workload.CHAT,
                            conversation_id=conversation)


@pytest.mark.parametrize("org", ["org-1", "org-2"], ids=["same-org", "other-org"])
async def test_a_request_in_the_system_prompt_is_never_reused_by_another_person(org: str) -> None:
    """Alice's request and name sit in the system prompt after the stable block. Another person who sends the same
    text on the same slot reuses at most the stable block (their own org's), never Alice's request."""
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    cache_params.declare_shared_prefix(STATIC["content"])
    with bind_call_context(_ctx_in("alice", "x", "org-1")):
        await _ask(client, _agent_turn(SECRET_REQUEST, "Alice, finance"))
    with bind_call_context(_ctx_in("mallory", "y", org)):
        response = await _ask(client, _agent_turn(SECRET_REQUEST, "Alice, finance"))
    head = server.bodies[-1]["messages"][0]["content"].split("\n\n<conversation id=")[0]
    assert "ACME" not in head and "Alice" not in head
    from tests.support.fake_llama import render

    # The salt's value: everything before it is the org's salt line, the stable block and the salt tag's name.
    salt_at = next(i for i, token in enumerate(render(server.bodies[-1])) if token.startswith("id=") and i > 8)
    cache_n = response.json()["timings"]["cache_n"]
    if org == "org-1":
        assert salt_at - 8 <= cache_n <= salt_at  # the org's stable block is still shared, nothing after it
    else:
        assert cache_n <= 8  # another org shares none of it


async def test_the_warmed_prefix_holds_the_org_salt_and_stable_block_only() -> None:
    from app.ai_mode import local_wire

    server = FakeLlama(total_slots=2)
    _, client = await _world("cpu", server)
    cache_params.declare_shared_prefix(STATIC["content"])
    with bind_call_context(_ctx("alice", "x")):
        await _ask(client, _agent_turn(SECRET_REQUEST, "Alice, finance"))
    [prefix] = list(local_wire._prefixes.values())
    [message] = prefix.template["messages"]
    assert message["content"].startswith("<organization id=") and message["content"].endswith(STATIC["content"])
    assert "ACME" not in json.dumps(prefix.template) and "Alice" not in json.dumps(prefix.template)


async def test_a_request_whose_stable_block_is_not_named_shares_and_warms_nothing() -> None:
    from app.ai_mode import local_wire

    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    cache_params.declare_shared_prefix("")
    with bind_call_context(_ctx("alice", "x")):
        await _ask(client, _agent_turn(SECRET_REQUEST, "Alice, finance"))
    with bind_call_context(_ctx("mallory", "y")):
        response = await _ask(client, _agent_turn(SECRET_REQUEST, "Alice, finance"))
    assert server.bodies[-1]["messages"][0]["content"].startswith("<conversation id=")
    assert response.json()["timings"]["cache_n"] <= 8
    assert not local_wire._prefixes


async def test_a_tool_schema_with_an_int64_bound_is_sent_and_its_prefix_kept_exactly() -> None:
    """A valid JSON integer no double holds (an MCP tool's int64 ``maximum``) must not stop the call nor hold its
    slot; prefixes that differ only in such an integer stay apart, and other prefixes keep their canonical digest."""
    from app.ai_mode.slots import lease_for
    from harness_core.contracts.canonical_json import canonical_digest

    def tools(bound: int) -> list[dict[str, Any]]:
        schema = {"type": "object", "properties": {"n": {"type": "integer", "maximum": bound}}}
        return [{"type": "function", "function": {"name": "count", "parameters": schema}}]

    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    digests = []
    for bound in (2**63 - 1, 2**63 - 2):
        with bind_call_context(_ctx("u1", "x")):
            response = await _ask(client, [STATIC, {"role": "user", "content": "q"}], tools=tools(bound))
        assert response.status_code == 200
        assert server.bodies[-1]["tools"] == tools(bound)
        digests.append(local_wire._prefixes["http://llm.internal:8080"].digest)
    assert digests[0] != digests[1]
    assert lease_for("http://llm.internal:8080", 1).held() == 0
    template = {"model": "gemma", "tools": TOOLS, "messages": [STATIC]}
    assert local_wire._prefix_digest(template) == canonical_digest(template)


async def test_a_failure_recording_the_prefix_frees_the_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ai_mode.slots import lease_for

    def broken(template: dict[str, Any]) -> str:
        raise RuntimeError("prefix bookkeeping failed")

    monkeypatch.setattr(local_wire, "_prefix_digest", broken)
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    with bind_call_context(_ctx("u1", "x")), pytest.raises(RuntimeError):
        await _ask(client, [STATIC, {"role": "user", "content": "q"}])
    assert lease_for("http://llm.internal:8080", 1).held() == 0


async def test_an_answer_streaming_past_its_lease_keeps_its_slot_until_it_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call without a time limit (gpu_large) streams past the lease's time to live: the slot stays its own while
    answer bytes keep coming, and is freed when the answer closes."""
    from app.ai_mode.slots import lease_for

    async def no_limit(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, None)

    monkeypatch.setattr(local_wire, "budget_for", no_limit)
    server = FakeLlama(total_slots=1)
    _, client = await _world("gpu_large", server)
    pool = lease_for("http://llm.internal:8080", 1)
    now = [0.0]
    pool._clock = lambda: now[0]
    more = asyncio.Event()

    class Tokens(httpx.AsyncByteStream):
        async def __aiter__(self):  # noqa: ANN204
            yield b"data: one\n\n"
            await more.wait()
            yield b"data: two\n\n"

    client._transport._inner = httpx.MockTransport(lambda request: httpx.Response(200, stream=Tokens()))
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "q"}], "stream": True}
    with bind_call_context(_ctx("u1", "x")):
        async with client.stream("POST", f"{ENDPOINT}/chat/completions", json=body) as response:
            chunks = response.aiter_raw()
            assert await anext(chunks) == b"data: one\n\n"
            now[0] = local_wire.LEASE_TTL_WITHOUT_TIMEOUT_S - 1
            more.set()
            assert await anext(chunks) == b"data: two\n\n"
            now[0] = local_wire.LEASE_TTL_WITHOUT_TIMEOUT_S + 1  # past the first lease, within the renewed one
            with pytest.raises(TimeoutError):
                await pool.acquire("y", interactive=True, timeout_s=0)
            assert pool.held() == 1
    assert pool.held() == 0


async def test_an_answer_without_a_time_limit_ends_when_the_server_falls_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its lease is renewed only while bytes come: a server silent for a whole lease ends the call before the lease
    could be taken back from it."""
    from app.ai_mode.slots import lease_for

    async def no_limit(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, None)

    monkeypatch.setattr(local_wire, "budget_for", no_limit)
    monkeypatch.setattr(local_wire, "STREAM_IDLE_S", 0.05)  # the limit under test, not a wait of this test
    server = FakeLlama(total_slots=1)
    _, client = await _world("gpu_large", server)

    class Silent(httpx.AsyncByteStream):
        async def __aiter__(self):  # noqa: ANN204
            yield b"data: one\n\n"
            await asyncio.Event().wait()
            yield b""

    client._transport._inner = httpx.MockTransport(lambda request: httpx.Response(200, stream=Silent()))
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "q"}], "stream": True}
    with bind_call_context(_ctx("u1", "x")), pytest.raises(httpx.ReadTimeout):
        async with client.stream("POST", f"{ENDPOINT}/chat/completions", json=body) as response:
            async for _ in response.aiter_raw():
                pass
    assert lease_for("http://llm.internal:8080", 1).held() == 0


def _answer_world(monkeypatch: pytest.MonkeyPatch, now: list[float]) -> None:
    """A cpu call with a 10 s time limit and a 400-token output limit (100 s of answer at the floor rate), on a clock
    the test moves."""
    from types import SimpleNamespace

    async def budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 400, 10.0)

    monkeypatch.setattr(local_wire, "budget_for", budget)
    monkeypatch.setattr(local_wire, "time", SimpleNamespace(monotonic=lambda: now[0]))


async def test_an_answer_that_started_is_not_cut_off_at_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The time limit is for an answer that never starts. One that started streams past it, to its output limit at
    `ANSWER_FLOOR_TOKENS_PER_S`, keeps its slot all that time, and is ended only past it."""
    from app.ai_mode.slots import lease_for

    now = [0.0]
    _answer_world(monkeypatch, now)
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    pool = lease_for("http://llm.internal:8080", 1)
    pool._clock = lambda: now[0]
    more, last = asyncio.Event(), asyncio.Event()

    class Tokens(httpx.AsyncByteStream):
        async def __aiter__(self):  # noqa: ANN204
            yield b"data: one\n\n"
            await more.wait()
            yield b"data: two\n\n"
            await last.wait()
            yield b"data: three\n\n"

    client._transport._inner = httpx.MockTransport(lambda request: httpx.Response(200, stream=Tokens()))
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "q"}], "stream": True}
    with bind_call_context(_ctx("u1", "x")):
        async with client.stream("POST", f"{ENDPOINT}/chat/completions", json=body) as response:
            chunks = response.aiter_raw()
            now[0] = 9.0  # the first words come just inside the limit
            assert await anext(chunks) == b"data: one\n\n"
            now[0] = 60.0  # past the 10 s limit and the first lease (40 s), within 9 + 100 s
            more.set()
            assert await anext(chunks) == b"data: two\n\n"
            with pytest.raises(TimeoutError):
                await pool.acquire("y", interactive=True, timeout_s=0)
            now[0] = 110.0  # past 9 + 100 s: a writer this slow has stalled
            last.set()
            with pytest.raises(httpx.ReadTimeout):
                await anext(chunks)
    assert pool.held() == 0


async def test_an_answer_that_never_starts_still_ends_at_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ai_mode.slots import lease_for

    now = [0.0]
    _answer_world(monkeypatch, now)
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    started = asyncio.Event()

    class Nothing(httpx.AsyncByteStream):
        async def __aiter__(self):  # noqa: ANN204
            started.set()
            await asyncio.Event().wait()
            yield b""

    client._transport._inner = httpx.MockTransport(lambda request: httpx.Response(200, stream=Nothing()))
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "q"}], "stream": True}
    with bind_call_context(_ctx("u1", "x")), pytest.raises(httpx.ReadTimeout):
        async with client.stream("POST", f"{ENDPOINT}/chat/completions", json=body) as response:
            now[0] = 10.5  # the server took the request and wrote nothing within the limit
            async for _ in response.aiter_raw():
                pass
    assert lease_for("http://llm.internal:8080", 1).held() == 0


@pytest.mark.parametrize(("status", "stream"), [(500, True), (200, False)], ids=["error-body", "not-streamed"])
async def test_only_a_streamed_answer_the_server_accepted_gets_its_writing_time(
    monkeypatch: pytest.MonkeyPatch, status: int, stream: bool,
) -> None:
    from app.ai_mode.slots import lease_for

    now = [0.0]
    _answer_world(monkeypatch, now)
    server = FakeLlama(total_slots=1)
    _, client = await _world("cpu", server)
    more = asyncio.Event()

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):  # noqa: ANN204
            yield b'{"error": "partial'
            await more.wait()
            yield b'"}'

    client._transport._inner = httpx.MockTransport(lambda request: httpx.Response(status, stream=Slow()))
    body = {"model": "gemma", "messages": [STATIC, {"role": "user", "content": "q"}], "stream": stream}
    with bind_call_context(_ctx("u1", "x")), pytest.raises(httpx.ReadTimeout):
        async with client.stream("POST", f"{ENDPOINT}/chat/completions", json=body) as response:
            chunks = response.aiter_raw()
            now[0] = 9.0
            await anext(chunks)
            now[0] = 11.0  # past the 10 s limit: no writing time was granted
            more.set()
            await anext(chunks)
    assert lease_for("http://llm.internal:8080", 1).held() == 0


@pytest.mark.parametrize(("body", "seconds"), [
    ({"max_tokens": 500}, 125.0),
    ({"max_completion_tokens": 300, "max_tokens": 500}, 75.0),
    ({"options": {"num_predict": 200}}, 50.0),
    ({"options": {"num_predict": -1}}, None),  # unlimited: the time limit alone applies
    ({}, None),
])
def test_an_answers_time_is_its_output_limit_at_the_floor_rate(body: dict[str, Any], seconds: float | None) -> None:
    assert local_wire._answer_time(body) == seconds


@pytest.mark.parametrize("field", cache_params.OUTPUT_FIELDS)
def test_a_thinking_calls_cap_counts_once_in_its_answer_time(field: str) -> None:
    # As `_send_planned` sends it: `_apply_thinking` has already added the cap to the output limit.
    body: dict[str, Any] = {field: 500, "reasoning_effort": "low"}
    cap = local_wire._apply_thinking(body, EndpointBudget(4000, 1200, 1200, 500, 90.0, thinking_tokens=256), llama=True)
    assert cap == 256 and body[field] == 756
    assert local_wire._answer_time(body) == 756 / local_wire.ANSWER_FLOOR_TOKENS_PER_S
