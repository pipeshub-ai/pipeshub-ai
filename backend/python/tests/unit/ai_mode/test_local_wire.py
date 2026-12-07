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
from tests.support.ai_mode_world import ModeConfig
from tests.support.fake_llama import FakeLlama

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
    assert sent["messages"][0] == STATIC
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
    salts = [b["messages"][1]["content"].split("\n", 1)[0] for b in server.bodies]
    assert salts[0] == salts[1] != salts[2]


@pytest.mark.parametrize("salted", [True, False], ids=["salt", "no-salt-negative-control"])
async def test_another_conversation_reuses_nothing_past_the_shared_prefix(
    salted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X asks first; Y then sends the same first message on the same slot. With the salt Y's reuse stops at the
    static prefix; without it (the negative control) Y reuses X's message, which a timing probe would reveal."""
    if not salted:
        monkeypatch.setattr(cache_params, "add_salt", lambda messages, salt: True)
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


async def test_history_starting_at_turn_three_carries_one_salt_on_its_first_user_message() -> None:
    server = FakeLlama()
    _, client = await _world("cpu", server)
    compacted = [STATIC, {"role": "user", "content": "turn three"}, {"role": "assistant", "content": "a3"},
                 {"role": "user", "content": "turn four"}]
    with bind_call_context(_ctx("u1", "x")):
        await _ask(client, compacted)
    texts = [m["content"] for m in server.bodies[0]["messages"]]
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
    salt = server.bodies[0]["messages"][1]["content"].split("id=", 1)[1].split("/>", 1)[0]
    for record in caplog.records:
        text = json.dumps(record.__dict__, default=str)
        assert salt not in text and "secret question text" not in text


async def test_a_call_past_its_time_limit_is_ended_and_its_slot_freed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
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

    assert lease_for("http://llm.internal:8080", 1, ttl_s=1).held() == 0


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
        assert body["messages"][0] == STATIC
        assert body["tools"] == TOOLS and body["max_tokens"] == 1
        nonce = body["messages"][1]["content"]
        assert nonce.startswith("<conversation id=") and "u1" not in nonce and "private words" not in nonce
    assert all(h.get("authorization") == "Bearer server-key" for h in server.headers)


async def test_a_private_call_without_the_secret_is_refused_before_it_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SECRET_KEY", raising=False)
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
        await asyncio.sleep(5)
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
    held = await lease_for("http://llm.internal:8080", 1, ttl_s=60).acquire("other", interactive=True, timeout_s=0)
    sdk = _sdk_client(client, monkeypatch)
    try:
        with bind_call_context(_ctx("u1", "x")), pytest.raises(openai.APITimeoutError) as raised:
            await sdk.chat.completions.create(model="gemma", messages=[STATIC, {"role": "user", "content": "q"}])
    finally:
        lease_for("http://llm.internal:8080", 1, ttl_s=60).release(held)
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
    pool = lease_for("http://llm.internal:8080", 1, ttl_s=60)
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
    pool = lease_for("http://llm.internal:8080", 1, ttl_s=60)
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


async def test_a_restart_found_during_a_warm_up_is_not_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A warm-up already running (after a probe) must not swallow the restart a call just found: the restart pass,
    which also refills the slots conversations used, runs after it."""
    calls: list[bool] = []
    hold = asyncio.Event()

    async def warm(key: str, *, restarted: bool = False) -> int:
        calls.append(restarted)
        if len(calls) == 1:
            await hold.wait()
        return 0

    monkeypatch.setattr(local_wire, "_warm", warm)
    local_wire._schedule_warm("http://llm.internal:8080")
    await asyncio.sleep(0)
    local_wire._schedule_warm("http://llm.internal:8080", restarted=True)
    hold.set()
    await _warmed()
    assert calls == [False, True]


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
    assert [b["messages"][0] for b in server.bodies] == [STATIC, STATIC]
    lines = [b["messages"][1]["content"].split("\n", 1)[0] for b in server.bodies]
    assert all(re.fullmatch(r"<conversation id=[0-9a-f]{32}/>", line) for line in lines), lines
    assert lines[0] != lines[1]
