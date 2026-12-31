"""A judge's model call (``runtime.judge_call()``) on the local wire: it takes only a free slot that holds no
conversation (``SlotLease.acquire_free``), never waits, never moves a conversation's affinity, is answered busy at
once (one attempt, with the SDK's default retries), keeps its slot for a grace after a cancel, and leaves the prefix
bookkeeping to the chat's calls."""

from __future__ import annotations

import asyncio
import logging
import random
import secrets
import time
from typing import Any

import httpx
import openai
import pytest
from langchain_openai import ChatOpenAI

from app.ai_mode import cache_params, local_wire, runtime
from app.ai_mode.caps import CapsStore, EndpointCaps
from app.ai_mode.local_wire import (
    JudgeCallRefused,
    LocalRuntimeSyncTransport,
    LocalRuntimeTransport,
)
from app.ai_mode.slots import SlotLease, lease_for
from app.services.model_identity.call_context import bind_call_context
from app.utils.error_class import provider_code
from tests.support.ai_mode_world import ModeConfig
from tests.support.eventually import until
from tests.support.fake_llama import FakeLlama
from tests.support.loop_clock import virtual_loop_time
from tests.unit.ai_mode.test_local_wire import ENDPOINT, ENTRY, STATIC, _ctx, _world
from tests.unit.ai_mode.test_timed_out_private_call_sent_once import SlowLlama

KEY = "http://llm.internal:8080"


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()
    cache_params.declare_shared_prefix(STATIC["content"])


class Counting(httpx.AsyncBaseTransport):
    """What the SDK hands the wire: one entry per attempt."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner, self.attempts = inner, 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            self.attempts += 1
        return await self.inner.handle_async_request(request)


def _messages(text: str = "hi") -> list[dict[str, str]]:
    return [STATIC, {"role": "user", "content": text}]


async def _busy_pool(client: httpx.AsyncClient) -> SlotLease:
    """Two slots: one holds conversation x's history (free), the other is held by another call."""
    with bind_call_context(_ctx("u1", "x")):
        await client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages()})
    pool = lease_for(KEY, 2)
    await pool.acquire("other", interactive=True, timeout_s=0, ttl_s=60)
    return pool


# -- TC-9 ---------------------------------------------------------------------------------------------------------

async def test_a_busy_judge_call_is_refused_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeLlama(total_slots=2)
    _, client = await _world("cpu", server)
    await _busy_pool(client)
    counting = Counting(client._transport)
    client._transport = counting
    model = ChatOpenAI(model="gemma", base_url=ENDPOINT, api_key="server-key", http_async_client=client)
    assert model.root_async_client.max_retries == 2, "the SDK's default retries"
    sent = len(server.bodies)
    with bind_call_context(_ctx("u1", "x")), runtime.judge_call():
        # The first call builds the SDK's client; the second is what a judge pays on every busy turn.
        with pytest.raises(openai.InternalServerError):
            await model.ainvoke("hi")
        # The loop's clock moves only by the waits the code makes: an SDK retry's backoff (0.5 s or more) moves it, a
        # refusal answered at once does not, whatever else the host is doing.
        virtual_loop_time(monkeypatch)
        loop = asyncio.get_running_loop()
        waited = []
        for _ in range(5):
            counting.attempts = 0
            started = loop.time()
            with pytest.raises(openai.InternalServerError) as raised:
                await model.ainvoke("hi")
            waited.append(loop.time() - started)
            assert counting.attempts == 1, "x-should-retry: false: the SDK sends no retry"
    assert len(server.bodies) == sent, "nothing reached the server"
    assert provider_code(raised.value) == "model_busy"
    assert max(waited) < 0.1, f"the refusal waited {sorted(waited)} s of the loop's clock"


async def test_a_busy_answer_the_sdk_may_retry_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: the same refusal without ``x-should-retry: false`` costs the SDK's retries."""
    from openai._base_client import BaseClient

    monkeypatch.setattr(BaseClient, "_calculate_retry_timeout", lambda *_, **__: 0.0)
    monkeypatch.setattr(local_wire, "_judge_busy", lambda request: httpx.Response(503, json={}, request=request))
    server = FakeLlama(total_slots=2)
    _, client = await _world("cpu", server)
    await _busy_pool(client)
    counting = Counting(client._transport)
    client._transport = counting
    model = ChatOpenAI(model="gemma", base_url=ENDPOINT, api_key="server-key", http_async_client=client)
    with bind_call_context(_ctx("u1", "x")), runtime.judge_call(), pytest.raises(openai.InternalServerError):
        await model.ainvoke("hi")
    assert counting.attempts > 1


async def test_a_judge_call_without_slot_accounting_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Private endpoint whose slots are not known (not llama.cpp): the call could queue behind the chat model."""
    server = FakeLlama(total_slots=2)
    config = ModeConfig("cpu", ai_models={"llm": [ENTRY]})
    runtime.remember_config_service(config)
    await CapsStore(config).put(ENDPOINT, EndpointCaps("vllm", server.n_ctx, server.total_slots, "g", "b", 1e12))
    client = httpx.AsyncClient(transport=server.transport())
    client._transport = LocalRuntimeTransport(client._transport, ENDPOINT, ENTRY)
    with bind_call_context(_ctx("u1", "x")), runtime.judge_call():
        response = await client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages()})
    assert response.status_code == 503 and response.headers["x-should-retry"] == "false"
    assert server.bodies == []


# -- TC-10 --------------------------------------------------------------------------------------------------------

async def _seeded_pool(rng: random.Random) -> tuple[SlotLease, list[Any]]:
    pool = SlotLease(rng.randint(1, 4), clock=time.monotonic)
    conversations = [f"c{i}" for i in range(6)]
    held: list[Any] = []
    for _ in range(rng.randint(0, 12)):
        action = rng.random()
        if action < 0.5 and pool.held() < pool.total_slots:
            held.append(await pool.acquire(rng.choice(conversations), interactive=True, timeout_s=0))
        elif action < 0.6 and pool.held() < pool.total_slots:
            lease = pool.try_take(rng.randrange(pool.total_slots))
            if lease is not None:
                held.append(lease)
        elif held:
            pool.release(held.pop(rng.randrange(len(held))))
    return pool, held


async def test_a_judge_call_leaves_the_conversations_slot_alone() -> None:
    took = refused = 0
    for seed in range(400):
        rng = random.Random(seed)
        pool, _ = await _seeded_pool(rng)
        waiter = None
        if rng.random() < 0.2 and pool.held() == pool.total_slots:
            waiter = asyncio.ensure_future(pool.acquire("w", interactive=True, timeout_s=5))
            assert await until(lambda pool=pool: bool(pool._waiters))
        affinity = list(pool._affinity.items())
        before = [(s.holder, s.conversation) for s in pool._slots]
        free = [i for i, (holder, _) in enumerate(before[: pool.total_slots]) if holder is None]
        lease = pool.acquire_free(ttl_s=30)
        assert list(pool._affinity.items()) == affinity, seed
        if lease is None:
            refused += 1
            assert (pool._waiters or not [i for i in free if before[i][1] is None]
                    or (pool.total_slots >= 3 and pool.total_slots - sum(h is not None for h, _ in before) <= 1)), seed
        else:
            took += 1
            assert not pool._waiters and lease.slot in free and before[lease.slot][1] is None, seed
            assert pool.total_slots < 3 or len(free) >= 2, seed
            assert lease.slot not in dict(affinity).values() or before[lease.slot][1] is None
            pool.release(lease)
            assert pool._slots[lease.slot].conversation is None
            # The conversations' own slots are where their next call goes.
            for conversation, slot in affinity:
                if before[slot][0] is None and slot != lease.slot:
                    main = await pool.acquire(conversation, interactive=True, timeout_s=0)
                    assert main.slot == slot and main.fresh == (before[slot][1] != conversation), seed
                    pool.release(main)
                    break
        if waiter is not None:
            waiter.cancel()
    assert took > 50 and refused > 50, (took, refused)


async def test_the_main_call_after_a_judge_reuses_its_own_slot() -> None:
    server = FakeLlama(total_slots=2)
    _, client = await _world("cpu", server)
    with bind_call_context(_ctx("u1", "x")):
        await client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages("q1")})
        with runtime.judge_call():
            judged = await client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages("is it whole?")})
        await client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages("q1 again")})
    assert judged.status_code == 200
    first, judge, again = (body["id_slot"] for body in server.bodies)
    assert judge != first and again == first
    assert lease_for(KEY, 2)._slots[judge].conversation is None


# -- TC-11 --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("when", ["before-the-answer", "mid-stream"])
async def test_a_cancelled_judge_call_keeps_its_slot_for_the_grace(monkeypatch: pytest.MonkeyPatch, when: str) -> None:
    monkeypatch.setattr(local_wire, "JUDGE_CANCEL_GRACE_S", 0.3)
    server = SlowLlama(5.0, stall_after_first_chunk=when == "mid-stream")
    config = ModeConfig("cpu", ai_models={"llm": [ENTRY]})
    runtime.remember_config_service(config)
    await CapsStore(config).put(ENDPOINT, EndpointCaps("llama_cpp", 8192, 2, "g", "b", 1e12))
    client = httpx.AsyncClient(transport=server)
    client._transport = LocalRuntimeTransport(server, ENDPOINT, ENTRY)
    pool = lease_for(KEY, 2)
    chunk = asyncio.Event()

    async def judge() -> None:
        with bind_call_context(_ctx("u1", "x")), runtime.judge_call():
            body = {"model": "gemma", "messages": _messages(), "stream": True}
            async with client.stream("POST", f"{ENDPOINT}/chat/completions", json=body) as response:
                async for _ in response.aiter_bytes():
                    chunk.set()
                    await asyncio.sleep(10)

    task = asyncio.ensure_future(judge())
    assert await until(lambda: server.requests == 1)
    if when == "mid-stream":
        await asyncio.wait_for(chunk.wait(), 5)
    assert pool.held() == 1 and chunk.is_set() == (when == "mid-stream")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pool.held() == 1, "the slot stays held through the grace"
    other = await pool.acquire("other", interactive=True, timeout_s=0)
    assert pool._slots[other.slot].conversation == "other"
    held_slot = next(i for i, s in enumerate(pool._slots) if s.holder is not None and i != other.slot)
    assert held_slot != other.slot
    pool.release(other)
    assert await until(lambda: pool.held() == 0, timeout=3)


# -- TC-12 --------------------------------------------------------------------------------------------------------

async def test_the_judge_scope_is_scoped_and_skips_prefix_bookkeeping(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeLlama(total_slots=2)
    _, client = await _world("cpu", server)
    local_wire._prefixes.clear()
    with bind_call_context(_ctx("u1", "x")):
        with runtime.judge_call(), caplog.at_level(logging.INFO, logger=local_wire.logger.name):
            assert runtime.in_judge_call()
            await client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages()})
        assert not runtime.in_judge_call()
        assert local_wire._prefixes == {}, "a judge's prompt is never the prefix to warm"
        assert [r.getMessage() for r in caplog.records].count("ai_mode.local_call") == 1, "observed as today"
        # Outside the scope a call waits for a slot as before, and is the prefix the chat warms.
        pool = lease_for(KEY, 2)
        held = [await pool.acquire(f"h{i}", interactive=True, timeout_s=0, ttl_s=60) for i in range(2)]

        async def free_soon() -> None:
            assert await until(lambda: bool(pool._waiters))
            pool.release(held[0])

        freeing = asyncio.ensure_future(free_soon())
        response = await client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages()})
        await freeing
        pool.release(held[1])
    assert response.status_code == 200 and KEY in local_wire._prefixes


def test_a_blocking_judge_call_is_refused() -> None:
    sent: list[httpx.Request] = []
    transport = LocalRuntimeSyncTransport(httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)))
    client = httpx.Client(transport=transport)
    with runtime.judge_call(), pytest.raises(JudgeCallRefused):
        client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages()})
    assert sent == []


def _warm(slots: set[int]) -> local_wire._Prefix:
    prefix = local_wire._prefixes[KEY]
    prefix.warmed.clear()
    prefix.warmed.update(slots)
    return prefix


@pytest.mark.parametrize("carries", [True, False])
async def test_a_judge_moves_only_its_own_slots_warmth(monkeypatch: pytest.MonkeyPatch, carries: bool) -> None:
    """A judge on a warmed slot reuses nothing when its prompt is another one: that is no restart, and the other slots
    stay warm. Its own slot stays warm when its prompt starts with the chat's shared prefix."""
    server = FakeLlama(total_slots=3)
    _, client = await _world("cpu", server)
    with bind_call_context(_ctx("u1", "x")):
        await client.post(f"{ENDPOINT}/chat/completions", json={"model": "gemma", "messages": _messages("q1")})
        prefix = _warm({0, 1, 2})
        warmed: list[Any] = []
        monkeypatch.setattr(local_wire, "_schedule_warm", lambda *a, **k: warmed.append((a, k)))
        if not carries:
            server.slots = [[] for _ in range(3)]
        body = {"model": "gemma", "messages": _messages("whole?"), **({} if carries else {"tools": [{"type": "function"}]})}
        with runtime.judge_call():
            assert (await client.post(f"{ENDPOINT}/chat/completions", json=body)).status_code == 200
    slot = server.bodies[-1]["id_slot"]
    assert local_wire._prefixes[KEY] is prefix and warmed == []
    assert prefix.warmed == ({0, 1, 2} if carries else {0, 1, 2} - {slot})


async def test_a_retained_lease_counts_against_the_judges_reserve() -> None:
    """Four slots shrink to three with slots 0 and 3 held: two slots are empty, one call is left, and it is the chat's."""
    pool = SlotLease(4)
    held = [pool.try_take(0), pool.try_take(3)]
    assert all(held)
    pool.resize(3)
    assert pool.acquire_free() is None
    assert (await pool.acquire("chat", interactive=True, timeout_s=0)).slot in (1, 2)


def test_acquire_free_through_its_signature() -> None:
    now = [100.0]
    pool = SlotLease(2, ttl_s=900, clock=lambda: now[0])
    lease = pool.acquire_free(ttl_s=7.5)
    assert lease is not None and lease.fresh and lease.waited_s == 0.0
    assert pool._slots[lease.slot].expires_at == 107.5
    now[0] = 108.0
    assert pool.acquire_free() is not None, "a lease past its time to live is taken back first"


def test_acquire_free_takes_back_an_expired_lease_first() -> None:
    """A holder past its time to live is gone: its slot is the judge's (the only slot, holding no conversation)."""
    now = [0.0]
    pool = SlotLease(1, clock=lambda: now[0])
    assert pool.try_take(0, ttl_s=5) is not None
    assert pool.acquire_free() is None
    now[0] = 6.0
    lease = pool.acquire_free()
    assert lease is not None and lease.slot == 0


# -- TC-24 --------------------------------------------------------------------------------------------------------

async def _simulate(seed: int, slots: int, users: int, *, bench: bool) -> tuple[int, int, int]:
    """Real SlotLease, a virtual clock. Each turn: a judge's acquire_free (0.05 s if it gets a slot), then the chat
    call (0.3-0.9 s), queued first come first served when every slot is held. Returns (ran, busy, empty slots)."""
    rng = random.Random(seed)
    now = [0.0]
    pool = SlotLease(slots, clock=lambda: now[0])
    events: list[tuple[float, int, str, Any]] = []
    order = iter(range(10**9))
    waiting: list[str] = []
    ran = busy = 0
    import heapq

    def at(time_s: float, kind: str, payload: Any) -> None:  # noqa: ANN401
        heapq.heappush(events, (time_s, next(order), kind, payload))

    conversations = {u: f"u{u}" for u in range(users)}
    question = [0]

    def conversation_of(user: int) -> str:
        if bench:
            question[0] += 1
            return f"bench-{question[0]}"
        return conversations[user] if rng.random() < 0.7 else f"u{user}-{rng.random()}"

    async def chat(user: int, conversation: str) -> None:
        if pool.held() < pool.total_slots and not pool._waiters:
            lease = await pool.acquire(conversation, interactive=True, timeout_s=0)
            at(now[0] + rng.uniform(0.3, 0.9), "chat_done", (user, lease))
        else:
            waiting.append((user, conversation))  # type: ignore[arg-type]

    for user in range(1 if bench else users):
        at(rng.expovariate(1 / 1.2), "turn", user)
    while events:
        now[0], _, kind, payload = heapq.heappop(events)
        if now[0] > 600:
            break
        if kind == "turn":
            conversation = conversation_of(payload)
            lease = pool.acquire_free(ttl_s=60)
            if lease is None:
                busy += 1
                await chat(payload, conversation)
            else:
                ran += 1
                at(now[0] + 0.05, "judge_done", (payload, lease, conversation))
        elif kind == "judge_done":
            user, lease, conversation = payload
            pool.release(lease)
            await chat(user, conversation)
        else:
            user, lease = payload
            pool.release(lease)
            if waiting:
                await chat(*waiting.pop(0))  # type: ignore[misc]
            at(now[0] + (0.0 if bench else rng.expovariate(1 / 1.2)), "turn", user)
    empty = sum(1 for s in pool._slots if s.conversation is None)
    return ran, busy, empty


async def test_busy_state_under_many_conversations_is_reported(capsys: pytest.CaptureFixture[str]) -> None:
    """The judge's slot rule is nearly always free on a one-user bench and nearly always busy under multi-user load:
    once the chat lands on the last slot holding no conversation, only a judge's release makes another. Measured
    again on a loaded site before any judge is switched on."""
    lines = []
    for slots in (2, 3, 4):
        ran, busy, _ = await _simulate(1, slots, 1, bench=True)
        lines.append(f"bench slots={slots}: judges ran {ran}, busy {busy}")
        assert busy <= ran // 10
    for slots, users in ((2, 3), (3, 6), (4, 10)):
        ran, busy, empty = await _simulate(2, slots, users, bench=False)
        lines.append(f"multi-user slots={slots} users={users}: busy {busy / (ran + busy):.0%}, empty slots at end {empty}")
        assert busy / (ran + busy) > 0.5 and empty <= 1
    with capsys.disabled():
        print("\n" + "\n".join(lines))
