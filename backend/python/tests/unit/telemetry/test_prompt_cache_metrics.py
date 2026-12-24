"""Prompt-cache metrics per route: token counters that add across workers, a rolling one-hour window per
(route, model) kept in process, the start-to-start gap between calls of one conversation as a histogram, and the
count of first calls whose tool list another person sent in the last five minutes.

The window sums tokens and divides once (a mean of per-call ratios weighs a 10-token call like a 100K one). Nothing
here keeps an id, a timestamp per person or any content past the call: gaps are only observed into buckets, people,
conversations and tool lists only as salted digests that expire.
"""

from __future__ import annotations

import asyncio
import random
import re
import threading
import time
import tracemalloc
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import fakeredis.aioredis
import pytest

from app import platform_events
from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.core.responses import TokenUsage
from app.agent_loop_lib.core.tool_schema import ToolSchema
from app.agents.agent_loop.model_call_events import ModelCallRequest, ToolListIds
from app.agents.agent_loop.usage_transport import (
    UsageReportingTransport,
    with_usage_reporting,
)
from app.plugins.telemetry import backend, flag, listeners
from app.plugins.telemetry.modules import prompt_cache_metrics as pcm
from app.plugins.telemetry_push import pusher
from tests.support.cpu_budget import thread_cpu
from tests.support.eventually import until
from tests.support.fresh_module import fresh_copy
from tests.support.settle import settle
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

if TYPE_CHECKING:
    from collections.abc import Iterator

MODEL = "claude-opus-5-5"


class _Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@dataclass
class _Instrument:
    calls: list[tuple[tuple[str, ...], float]] = field(default_factory=list)

    def set(self, *labels: str, value: float) -> None:
        self.calls.append((labels, value))

    def inc(self, *labels: str, value: float = 1.0) -> None:
        self.calls.append((labels, value))

    def observe(self, *labels: str, value: float) -> None:
        self.calls.append((labels, value))

    def clear(self) -> None:
        self.calls.clear()

    def total(self, *labels: str) -> float:
        return sum(v for got, v in self.calls if got == labels)


def _usage(read: int, write: int, uncached: int, write_1h: int = 0) -> TokenUsage:
    return TokenUsage(
        input_tokens=read + write + uncached, cache_read_tokens=read, cache_write_tokens=write,
        cache_write_1h_tokens=write_1h, cache_reported=True,
    )


# A recorded-shape trace of one route: (seconds after start, read, write, uncached, 1h part of write).
_TRACE = [
    (0, 0, 6_000, 400, 0),            # first call writes the prefix
    (20, 6_000, 900, 300, 0),         # tool loop reads it
    (45, 6_900, 700, 200, 0),
    (400, 0, 7_800, 500, 7_800),      # past 5 minutes: written again, for an hour
    (3_670, 7_800, 1_000, 100, 0),    # the first call, and the minute it fell in, are now older than an hour
]


def hand_count(rows: list[tuple[int, int, int, int, int]]) -> tuple[float, float, float]:
    read = sum(r[1] for r in rows)
    write = sum(r[2] for r in rows)
    uncached = sum(r[3] for r in rows)
    hour = sum(r[4] for r in rows)
    total = read + write + uncached
    # Opus 5.5: reads at 5% of input, 5m writes 1.25x, 1h writes 2x.
    cost = uncached + 0.05 * read + 1.25 * (write - hour) + 2.0 * hour
    return read / total, write / read, cost / total


def _multiple(usage: TokenUsage) -> float | None:
    return pcm.get_pricing(MODEL).input_cost_multiple(usage)


def check_window(window: pcm.CacheWindow, clock: _Clock) -> None:
    for at, read, write, uncached, hour in _TRACE:
        clock.now = 1_000.0 + at
        usage = _usage(read, write, uncached, hour)
        window.add("main", MODEL, usage, _multiple(usage))
    stats = window.stats("main", MODEL)
    assert stats is not None
    hit, write_read, multiple = hand_count(_TRACE[1:])
    assert stats.calls == 4
    assert stats.hit_rate == pytest.approx(hit)
    assert stats.write_read_ratio == pytest.approx(write_read)
    assert stats.input_cost_multiple == pytest.approx(multiple)


def test_window_matches_a_hand_count() -> None:
    clock = _Clock()
    check_window(pcm.CacheWindow(clock=clock), clock)


def test_window_skips_unknown_calls_and_bounds_its_keys() -> None:
    clock = _Clock()
    window = pcm.CacheWindow(clock=clock, max_keys=2)
    window.add("main", MODEL, TokenUsage(input_tokens=500), None)
    assert window.stats("main", MODEL) is None
    for route in ("main", "intent", "auto_compact"):
        window.add(route, MODEL, _usage(10, 0, 10), 0.55)
    assert window.stats("main", MODEL) is None  # the least recently used key went first
    assert window.stats("auto_compact", MODEL) is not None


def test_mutant_mean_of_ratios_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """A window that weighs every call alike (a mean of per-call ratios) must fail the hand count."""
    add = pcm.CacheWindow.add

    def as_if_every_call_had_1000_tokens(
        self: pcm.CacheWindow, route: str, model: str, usage: TokenUsage, multiple: float | None,
    ) -> None:
        scale = 1_000 / usage.input_tokens
        add(self, route, model, usage.model_copy(update={
            name: round(getattr(usage, name) * scale)
            for name in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens")
        }), multiple)

    monkeypatch.setattr(pcm.CacheWindow, "add", as_if_every_call_had_1000_tokens)
    clock = _Clock()
    with pytest.raises(AssertionError):
        check_window(pcm.CacheWindow(clock=clock), clock)


def test_gap_histogram_observes_start_to_start_gaps_per_conversation_and_route() -> None:
    clock = _Clock()
    gaps = pcm.ConversationGaps(clock=clock, max_conversations=2)
    assert gaps.gap("conv-1", "main") is None
    clock.now += 30
    assert gaps.gap("conv-1", "main") == 30
    assert gaps.gap("conv-1", "intent") is None
    clock.now += 400
    assert gaps.gap("conv-1", "main") == 400
    assert gaps.gap("conv-2", "main") is None
    assert gaps.gap("conv-3", "main") is None  # bounded: conv-1's main entry is the oldest and goes
    assert gaps.gap("conv-1", "main") is None


def test_gap_entries_leave_after_a_day_and_hold_no_conversation_id() -> None:
    clock = _Clock()
    gaps = pcm.ConversationGaps(clock=clock)
    gaps.gap("conv-secret-1", "main")
    assert "conv-secret-1" not in repr(gaps.__dict__)
    clock.now += pcm.GAP_KEEP_S + 1
    gaps.gap("conv-2", "main")
    assert len(gaps._last) == 1  # conv-secret-1 went without being touched again


def test_a_start_older_than_the_last_one_observes_no_negative_gap() -> None:
    gaps = pcm.ConversationGaps(clock=_Clock())
    gaps.gap("c", "sub_agent", at=100.0)
    assert gaps.gap("c", "sub_agent", at=95.0) is None  # concurrent calls: started earlier, finished later
    assert gaps.gap("c", "sub_agent", at=130.0) == 30.0


def test_gap_buckets_bracket_the_cache_lifetimes() -> None:
    assert {300, 3_600}.issubset(pcm.GAP_BUCKETS_S)


def test_route_label_drops_the_part_after_the_colon() -> None:
    assert pcm.route_label("sub_agent:research_helper") == "sub_agent"
    assert pcm.route_label("main") == "main"


def test_only_explicit_breakpoint_models_count() -> None:
    assert pcm.explicit_cache_model("claude-opus-5-5")
    assert pcm.explicit_cache_model("us.anthropic.claude-sonnet-5-5")
    assert pcm.explicit_cache_model("gpt-5.6-terra")
    assert not pcm.explicit_cache_model("gpt-5.4")
    assert not pcm.explicit_cache_model("gemini-3-flash")


_TOOLS = [ToolSchema(name="search", description="d", input_schema={"type": "object"})]


async def check_matcher(matcher: pcm.SharedPrefixMatcher, clock: _Clock) -> None:
    digest = pcm.tools_digest(_TOOLS)
    assert not await matcher.sender(MODEL, digest, "org:alice")
    assert not await matcher.sender(MODEL, digest, "org:alice")  # the same person never counts
    # Only salted digests are kept, checked while alice is still held.
    held = repr(matcher.__dict__)
    assert "alice" not in held and "search" not in held, "a person or a tool name is held in the clear"
    clock.now += 120
    assert await matcher.sender(MODEL, digest, "org:bob")
    assert not await matcher.sender("other-model", digest, "org:carol")
    clock.now += 301
    assert not await matcher.sender(MODEL, digest, "org:carol"), "alice and bob must expire after five minutes"


async def test_shareable_first_call_needs_another_person_within_five_minutes() -> None:
    clock = _Clock()
    await check_matcher(pcm.SharedPrefixMatcher(clock=clock), clock)


async def test_mutant_matcher_without_expiry_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pcm, "SHARED_PREFIX_TTL_S", float("inf"))
    clock = _Clock()
    with pytest.raises(AssertionError, match="expire"):
        await check_matcher(pcm.SharedPrefixMatcher(clock=clock), clock)


async def test_mutant_matcher_holding_raw_principals_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pcm, "_digest", lambda _salt, value: value)
    clock = _Clock()
    with pytest.raises(AssertionError, match="in the clear"):
        await check_matcher(pcm.SharedPrefixMatcher(clock=clock), clock)


async def test_principal_digests_leave_after_two_windows_without_a_touch() -> None:
    """Kept while a late sample (up to one window after its call started) can still match them, then dropped."""
    clock = _Clock()
    matcher = pcm.SharedPrefixMatcher(clock=clock)
    await matcher.sender(MODEL, "tools-a", "org:alice")
    clock.now += pcm.SHARED_PREFIX_TTL_S + 1
    await matcher.sender(MODEL, "tools-b", "org:bob")  # another pair: tools-a is never touched again
    assert len(matcher._senders) == 2
    clock.now += pcm.SHARED_PREFIX_TTL_S
    await matcher.sender(MODEL, "tools-b", "org:bob")
    assert len(matcher._senders) == 1


async def test_the_matcher_holds_at_most_max_keys_pairs() -> None:
    clock = _Clock()
    matcher = pcm.SharedPrefixMatcher(clock=clock, max_keys=8)
    for i in range(50):
        await matcher.sender(MODEL, f"tools-{i}", "org:alice")
    assert len(matcher._senders) == 8


def check_redis_holds_digests_only(server: fakeredis.FakeServer) -> None:
    """Every key is the namespace plus a 32-hex digest, every member a 32-hex digest with a time bucket and its edge: no
    person, model or tool text."""
    client = fakeredis.FakeRedis(server=server)
    keys = [k.decode() for k in client.keys("*")]
    assert keys, "nothing was written"
    for key in keys:
        assert re.fullmatch(r"ns:prompt-cache:senders:[0-9a-f]{32}", key), f"key holds more than a digest: {key}"
        for member in client.zrange(key, 0, -1):
            assert re.fullmatch(r"[0-9a-f]{32}:\d+:(lo|hi)", member.decode()), f"member is not a digest: {member!r}"
    held = repr(keys) + repr([client.zrange(k, 0, -1) for k in keys])
    for raw in ("alice", "bob", MODEL, "search"):
        assert raw not in held, f"{raw!r} is held in Redis"


async def test_two_workers_match_each_other_through_redis() -> None:
    """Two processes of the install: separate matchers, one Redis, the install's salt."""
    server = fakeredis.FakeServer()
    salt = b"s" * 32
    clock = _Clock(1_700_000_000.0)

    def worker() -> pcm.RedisSharedPrefixMatcher:
        client = fakeredis.aioredis.FakeRedis(server=server)
        return pcm.RedisSharedPrefixMatcher(lambda: client, "ns", salt, clock=clock)

    one, two = worker(), worker()
    digest = pcm.tools_digest(_TOOLS)
    assert not await one.sender(MODEL, digest, "org:alice")
    clock.now += 60
    assert await two.sender(MODEL, digest, "org:bob")
    assert not await two.sender("other-model", digest, "org:bob")
    check_redis_holds_digests_only(server)
    keys = [k.decode() for k in await fakeredis.aioredis.FakeRedis(server=server).keys("*")]
    clock.now += 301
    assert not await one.sender(MODEL, digest, "org:carol"), "senders expire after five minutes in Redis too"
    ttl = await fakeredis.aioredis.FakeRedis(server=server).pttl(keys[0])
    assert 0 < ttl <= 2 * 300_000  # a late sample can still match it (scored by its call's start)


_EVENTS = {"agent.model_call.started": pcm.call_started, "agent.model_call.finished": pcm.call_finished}


@pytest.fixture(autouse=True)
def _the_plugin_listens() -> Iterator[None]:
    """As the telemetry plug-in subscribes: the transports reach this module only through platform events."""
    added = [
        platform_events.on(name, handler)
        for name, handler in _EVENTS.items()
        if not platform_events.is_listening(name, handler)
    ]
    yield
    for unsubscribe in added:
        unsubscribe()


def _request(
    *, conversation_id: str | None = None, principal: str | None = None, opening: bool = False,
) -> ModelCallRequest:
    return ModelCallRequest(conversation_id=conversation_id, principal_key=principal, opening=opening)


@pytest.fixture(autouse=True)
def _collecting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Recording is on (telemetry allowed, and the admin's consent given where recording waits for it); the tests that
    turn either off do so themselves."""
    monkeypatch.setenv("TELEMETRY_COLLECTION_FLAG", "true")
    monkeypatch.setattr(flag._Consent, "given", True)  # pyright: ignore[reportPrivateUsage]


@pytest.fixture
def instruments(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Instrument]:
    fakes = {name: _Instrument() for name in ("PROMPT_TOKENS", "COST_TOKENS", "CALLS", "CALL_GAP", "SHAREABLE_FIRST_CALLS")}
    for name, fake in fakes.items():
        monkeypatch.setattr(pcm, name, fake)
    clock = _Clock()
    monkeypatch.setattr(pcm, "WINDOW", pcm.CacheWindow(clock=clock))
    monkeypatch.setattr(pcm, "GAPS", pcm.ConversationGaps())
    monkeypatch.setattr(pcm, "SHARED_PREFIX", pcm.SharedPrefixMatcher())
    monkeypatch.setattr(pcm, "SENDERS", pcm.SenderQueue())
    return fakes


async def _call(
    conversation: str, principal: str, *, new: bool = True, usage: TokenUsage | None = None,
    inner: ScriptedTransport | None = None, tools: list[ToolSchema] | None = None,
) -> None:
    inner = inner or ScriptedTransport().add_text("ok", usage=usage or _usage(900, 100, 50))
    inner._model = MODEL
    transport = UsageReportingTransport(
        inner, lambda *_: None, model_calls=_request(conversation_id=conversation, principal=principal, opening=new),
    )
    await transport.complete([UserMessage(content="hi")], _TOOLS if tools is None else tools)


async def test_transport_feeds_the_metrics(instruments: dict[str, _Instrument]) -> None:
    await _call("conv-1", "org:alice")
    await _call("conv-1", "org:alice")
    await _call("conv-2", "org:bob")
    await _call("conv-3", "org:carol", new=False)
    await _call("conv-4", "org:dave", usage=TokenUsage(input_tokens=10))
    await pcm.SENDERS.idle()

    await _call("conv-5", "org:erin", new=False, usage=_usage(0, 300, 40, write_1h=200))
    await pcm.SENDERS.idle()
    tokens = instruments["PROMPT_TOKENS"]
    # write_1h counts the hour's part of the writes only, inside write.
    assert tokens.total("main", MODEL, "write_1h") == 200
    assert tokens.total("main", MODEL, "write") == 4 * 100 + 300
    assert tokens.total("main", MODEL, "read") == 4 * 900
    assert tokens.total("main", MODEL, "uncached") == 4 * 50 + 40
    assert instruments["COST_TOKENS"].total("main", MODEL) == pytest.approx(
        4 * (50 + 0.05 * 900 + 1.25 * 100) + (40 + 1.25 * 100 + 2.0 * 200),
    )
    assert ("main", MODEL, "true") in {labels for labels, _ in instruments["CALLS"].calls}
    assert ("main", MODEL, "false") in {labels for labels, _ in instruments["CALLS"].calls}
    # conv-1's second call is the only one with a previous call in its conversation.
    assert [labels for labels, _ in instruments["CALL_GAP"].calls] == [("main",)]
    # bob (conv-2) and dave (conv-4) open a conversation with the tool list alice sent: dave counts though his
    # provider reported no cache counts. conv-1's second call is no first call; conv-3 continues an older conversation.
    assert [labels for labels, _ in instruments["SHAREABLE_FIRST_CALLS"].calls] == [
        ("scripted", MODEL, "main", "unlisted"),
    ] * 2
    for instrument in instruments.values():
        for labels, _ in instrument.calls:
            assert not {"conv-1", "org:alice", "org:bob"} & set(labels)


async def test_a_sender_mid_conversation_counts(instruments: dict[str, _Instrument]) -> None:
    """Alice sends the base tools on a later call of an old conversation; Bob opens a new one a minute later."""
    await _call("conv-old", "org:alice", new=False)
    await _call("conv-new", "org:bob")
    await pcm.SENDERS.idle()
    assert len(instruments["SHAREABLE_FIRST_CALLS"].calls) == 1


async def test_a_model_without_explicit_breakpoints_is_not_counted(instruments: dict[str, _Instrument]) -> None:
    for conversation, principal in (("c1", "org:alice"), ("c2", "org:bob")):
        inner = ScriptedTransport().add_text("ok", usage=_usage(900, 100, 50))
        inner._model = "gpt-5.4"
        await UsageReportingTransport(
            inner, lambda *_: None, model_calls=_request(conversation_id=conversation, principal=principal, opening=True),
        ).complete([UserMessage(content="hi")], _TOOLS)
    await pcm.SENDERS.idle()
    assert instruments["SHAREABLE_FIRST_CALLS"].calls == []


class _SlowTransport(ScriptedTransport):
    def __init__(self, seconds: float) -> None:
        super().__init__()
        self.seconds = seconds
        self.add_text("ok", usage=_usage(900, 100, 50))

    async def complete(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        _CLOCK.now += self.seconds
        return await super().complete(*args, **kwargs)


_CLOCK = _Clock(10_000.0)


async def test_gap_is_start_to_start_when_calls_take_time(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Call 1 starts at T and takes 120 s; call 2 starts at T+150: the gap is 150, not the 30 s between them."""
    monkeypatch.setattr(pcm.time, "monotonic", _CLOCK)
    await _call("conv-slow", "org:alice", inner=_SlowTransport(120))
    _CLOCK.now += 30
    await _call("conv-slow", "org:alice", inner=_SlowTransport(5))
    assert [value for _, value in instruments["CALL_GAP"].calls] == [150.0]


async def test_counters_add_across_workers_where_ratios_would_not() -> None:
    """Two workers' counters sum to the fleet's hit rate; a mean of their two ratios would not."""
    worker_a = (_usage(9_000, 1_000, 0), _usage(9_000, 1_000, 0))
    worker_b = (_usage(0, 1_000, 99_000),)
    read = sum(u.cache_read_tokens for u in (*worker_a, *worker_b))
    prompt = sum(u.input_tokens for u in (*worker_a, *worker_b))
    assert read / prompt == pytest.approx(18_000 / 120_000)
    assert (0.9 + 0.0) / 2 != pytest.approx(read / prompt)


async def test_no_id_in_exported_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh random ids through the transport into a real Prometheus registry: none appears in the text."""
    monkeypatch.setattr(flag._Consent, "given", True)  # where recording waits for an admin's consent
    monkeypatch.setattr(pcm, "WINDOW", pcm.CacheWindow())
    monkeypatch.setattr(pcm, "GAPS", pcm.ConversationGaps())
    seed = random.randrange(2**32)
    rng = random.Random(seed)
    registry = backend.PrometheusBackend()
    for name, metric in (
        ("PROMPT_TOKENS", registry.counter("t_prompt", "t", ["route", "model", "kind"])),
        ("COST_TOKENS", registry.counter("t_cost", "t", ["route", "model"])),
        ("CALLS", registry.counter("t_calls", "t", ["route", "model", "reported"])),
        ("CALL_GAP", registry.histogram("t_gap", "t", ["route"], pcm.GAP_BUCKETS_S)),
        ("SHAREABLE_FIRST_CALLS", registry.counter("t_shareable", "t", ["provider", "model", "route", "tool_set"])),
    ):
        monkeypatch.setattr(pcm, name, metric)
    monkeypatch.setattr(pcm, "SHARED_PREFIX", pcm.SharedPrefixMatcher())
    monkeypatch.setattr(pcm, "GAPS", pcm.ConversationGaps())
    monkeypatch.setattr(pcm, "SENDERS", pcm.SenderQueue())
    ids = [(f"conv-{rng.getrandbits(64):x}", f"org-{rng.getrandbits(32):x}:user-{rng.getrandbits(64):x}") for _ in range(40)]
    for conversation, principal in ids:
        await _call(conversation, principal)
        await _call(conversation, principal)
    await pcm.SENDERS.idle()
    text = registry.serialize()
    assert re.search(r'^t_calls_total\{.*\} 80\.0$', text, re.M), "nothing was recorded"
    leaked = [value for pair in ids for value in pair if value in text]
    assert not leaked, f"seed {seed}: {leaked[:3]}"
    assert "search" not in text


async def test_memory_bounded_at_caps() -> None:
    """Every structure at its cap stays well under 32 MB."""
    tracemalloc.start()
    window = pcm.CacheWindow(clock=_Clock())
    for i in range(256):
        for minute in range(60):
            window._clock = _Clock(1_000.0 + minute * 60)  # type: ignore[method-assign]
            window.add(f"r{i}", MODEL, _usage(10, 10, 10), 0.5)
    gaps = pcm.ConversationGaps()
    for i in range(10_000):
        gaps.gap(f"conv-{i}", "main", at=float(i))
    matcher = pcm.SharedPrefixMatcher()
    for i in range(1_024):
        for p in range(64):
            await matcher.sender(MODEL, f"t{i}", f"org:{p}")
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 32 * 1024 * 1024


def test_the_pusher_leaves_the_local_families_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flag._Consent, "given", True)
    registry = backend.PrometheusBackend()
    registry.counter("pipeshub_llm_cache_calls_total", "t", ["route", "model", "reported"]).inc("main", "m", "true")
    registry.histogram("pipeshub_llm_call_gap_seconds", "t", ["route"], (1.0,)).observe("main", value=0.5)
    registry.counter("pipeshub_http_requests_total", "t", ["route"]).inc("/x")
    text = registry.serialize()
    assert "pipeshub_llm_cache_calls_total{" in text and "pipeshub_llm_call_gap_seconds_bucket" in text
    sent = pusher.without_local_only(text)
    assert "pipeshub_http_requests_total" in sent
    assert not re.search(r"pipeshub_llm_cache|pipeshub_llm_call_gap|\bmodel=", sent)


def test_every_prompt_cache_family_is_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Declared on a registry this test owns, so the check holds whichever backend the process started with."""
    monkeypatch.setattr(backend, "METRICS_BACKEND", backend.PrometheusBackend())
    module = fresh_copy(pcm)
    names = [
        m._metric._name for m in (
            module.PROMPT_TOKENS, module.COST_TOKENS, module.CALLS, module.CALL_GAP, module.SHAREABLE_FIRST_CALLS,
            module.SENDER_SAMPLES_DROPPED,
        )
    ]
    assert len(names) == 6
    assert all(n.startswith(backend.LOCAL_ONLY_PREFIXES) for n in names)


def test_the_monotonic_clock_is_the_one_the_start_handler_reads() -> None:
    assert pcm.ConversationGaps()._clock is time.monotonic


class _SlowMatcher:
    """A sender store that answers after ``seconds``, or never: what a slow or hung Redis looks like."""

    def __init__(self, seconds: float, answer: bool = True) -> None:
        self.seconds = seconds
        self.answer = answer
        self.calls = 0
        self.answered = 0

    async def sender(self, model: str, tool_digest: str, principal: str, *, ago: float = 0.0) -> bool:
        self.calls += 1
        await asyncio.sleep(self.seconds)
        self.answered += 1
        return self.answer


def _fresh_senders(monkeypatch: pytest.MonkeyPatch, matcher: object, *, max_pending: int = 1_000) -> Any:  # noqa: ANN401
    monkeypatch.setattr(pcm, "SHARED_PREFIX", matcher)
    monkeypatch.setattr(pcm, "MAX_PENDING_SENDERS", max_pending)
    senders = pcm.SenderQueue()
    monkeypatch.setattr(pcm, "SENDERS", senders)
    return senders


async def test_a_main_call_never_waits_for_the_sender_store(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telemetry adds no latency to a call: with a store that never answers, the call returns, and the store call is
    still pending when it does (an order, not a duration; `settle` only ends a hang)."""
    store = _SlowMatcher(3_600.0)
    _fresh_senders(monkeypatch, store)
    await settle(_call("conv-fast", "org:alice"))
    assert store.answered == 0
    assert await until(lambda: store.calls == 1), "the sample never reached the store"
    assert store.answered == 0, "the call waited for the sender store"


async def test_samples_still_count_when_the_store_is_healthy(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    senders = _fresh_senders(monkeypatch, pcm.SharedPrefixMatcher())
    await _call("conv-a", "org:alice")
    await _call("conv-b", "org:bob")
    await settle(senders.idle())
    assert len(instruments["SHAREABLE_FIRST_CALLS"].calls) == 1


async def test_a_full_queue_drops_samples_and_counts_them(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    dropped = _Instrument()
    monkeypatch.setattr(pcm, "SENDER_SAMPLES_DROPPED", dropped)
    _fresh_senders(monkeypatch, _SlowMatcher(60.0), max_pending=1)
    await _call("conv-0", "org:p0")
    await asyncio.sleep(0)  # the drainer takes it to the (hung) store
    for i in range(1, 4):
        await _call(f"conv-{i}", f"org:p{i}")
    # One with the store, one waiting in the queue: the other two are dropped, never waited for.
    assert dropped.total("queue_full") == 2


async def test_a_store_that_fails_or_hangs_drops_the_sample(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    dropped = _Instrument()
    monkeypatch.setattr(pcm, "SENDER_SAMPLES_DROPPED", dropped)
    monkeypatch.setattr(pcm, "SENDER_TIMEOUT_S", 0.05)
    senders = _fresh_senders(monkeypatch, _SlowMatcher(60.0))
    await _call("conv-hung", "org:alice")
    await settle(senders.idle())
    assert dropped.total("failed") == 1
    assert instruments["SHAREABLE_FIRST_CALLS"].calls == []


def _large_mcp_tools(n: int) -> list[ToolSchema]:
    """Tools the size an MCP server sends: a long description and a deep input schema each."""
    schema = {
        "type": "object",
        "properties": {f"field_{i}": {"type": "string", "description": "x" * 120, "enum": [f"v{j}" for j in range(8)]}
                       for i in range(12)},
        "required": [f"field_{i}" for i in range(6)],
    }
    return [ToolSchema(name=f"mcp__server__tool_{i}", description="d" * 600, input_schema=schema) for i in range(n)]


async def test_a_large_tool_list_adds_under_a_millisecond_to_the_call(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hashing 300 large tools takes milliseconds: it must happen off the call's path. Compared with that hashing,
    timed in the same run, so a faster or slower machine moves both."""
    tools = _large_mcp_tools(300)
    with thread_cpu() as hashing:
        pcm.tools_digest(tools)
    inner = ScriptedTransport()
    inner._model = MODEL  # pyright: ignore[reportPrivateUsage]
    transport = UsageReportingTransport(inner, lambda *_: None, model_calls=_request(conversation_id="c", principal="org:a"))
    transport._started(tools, MODEL)  # pyright: ignore[reportPrivateUsage]
    costs = []
    for _ in range(5):
        with thread_cpu() as call:
            transport._started(list(tools), MODEL)  # pyright: ignore[reportPrivateUsage]
        costs.append(call.seconds)
    # This thread's CPU time: the digest runs in a worker thread, off this one.
    assert min(costs) < hashing.seconds / 10, (
        f"announcing the call took {min(costs) * 1000:.2f} ms of the loop's thread; hashing takes {hashing.seconds * 1000:.2f} ms"
    )
    assert pcm.SENDERS.drains() == 1, "the call's sender was queued"
    await pcm.SENDERS.idle()


def test_one_drain_per_loop_when_loops_alternate(monkeypatch: pytest.MonkeyPatch) -> None:
    senders = pcm.SenderQueue()
    monkeypatch.setattr(pcm, "SENDERS", senders)
    monkeypatch.setattr(pcm, "SHARED_PREFIX", pcm.SharedPrefixMatcher())
    loops = [asyncio.new_event_loop(), asyncio.new_event_loop()]

    async def offer() -> None:
        senders.offer(MODEL, _TOOLS, "org:a", first_call=False, provider="p", route="main")
        await senders.idle()

    try:
        for _ in range(10):
            for loop in loops:
                loop.run_until_complete(offer())
        assert senders.drains() == 2
    finally:
        senders.stop()
        for loop in loops:
            loop.run_until_complete(asyncio.sleep(0))
            loop.close()


async def test_close_stops_the_drain_and_ignores_late_offers(monkeypatch: pytest.MonkeyPatch) -> None:
    senders = pcm.SenderQueue()
    monkeypatch.setattr(pcm, "SENDERS", senders)
    monkeypatch.setattr(pcm, "SHARED_PREFIX", pcm.SharedPrefixMatcher())
    senders.offer(MODEL, _TOOLS, "org:a", first_call=False, provider="p", route="main")
    assert senders.drains() == 1
    await pcm.close_shared_prefix_store()
    await asyncio.sleep(0)
    assert senders.drains() == 0
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "prompt-cache-senders" and not t.done()]
    assert not senders._drains, "a stopped queue keeps no loop's drain"  # pyright: ignore[reportPrivateUsage]
    senders.offer(MODEL, _TOOLS, "org:a", first_call=False, provider="p", route="main")  # a call after shutdown
    assert senders.drains() == 0
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "prompt-cache-senders" and not t.done()]


async def test_a_rebind_after_close_records_again(monkeypatch: pytest.MonkeyPatch) -> None:
    senders = pcm.SenderQueue()
    monkeypatch.setattr(pcm, "SENDERS", senders)
    monkeypatch.setattr(pcm, "SHARED_PREFIX", pcm.SharedPrefixMatcher())
    monkeypatch.setattr(pcm, "METRICS_BACKEND", backend.NoopBackend())  # binding keeps the in-process matcher
    await pcm.close_shared_prefix_store()
    await pcm.bind_shared_prefix_store(None, None)
    senders.offer(MODEL, _TOOLS, "org:a", first_call=False, provider="p", route="main")
    try:
        assert senders.drains() == 1, "rebinding after a close must start the senders again"
        await senders.idle()
    finally:
        senders.stop()


async def test_a_dead_drain_is_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    senders = pcm.SenderQueue()
    monkeypatch.setattr(pcm, "SENDERS", senders)
    monkeypatch.setattr(pcm, "SHARED_PREFIX", pcm.SharedPrefixMatcher())
    try:
        senders.offer(MODEL, _TOOLS, "org:a", first_call=False, provider="p", route="main")
        await senders.idle()
        (dead,) = [t for t in asyncio.all_tasks() if t.get_name() == "prompt-cache-senders"]
        dead.cancel()
        await until(dead.done)
        assert senders.drains() == 0
        senders.offer(MODEL, _TOOLS, "org:b", first_call=False, provider="p", route="main")
        assert senders.drains() == 1, "a drain that died is replaced on the next offer"
        await senders.idle()
    finally:
        senders.stop()


@pytest.fixture(autouse=True)
def _no_remembered_tool_digests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pcm, "_TOOL_DIGESTS", OrderedDict())
    monkeypatch.setattr(pcm, "_LIST_DIGESTS", OrderedDict())


def test_a_tool_seen_before_is_not_digested_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later request's list of the same tools (new objects, as every turn builds them) reuses each tool's digest; a
    changed tool is digested anew, and so is the list."""
    canonical: list[object] = []
    real = pcm.canonical_sha256

    def counted(value: object) -> str:
        canonical.append(value)
        return real(value)

    monkeypatch.setattr(pcm, "canonical_sha256", counted)
    first = pcm.tools_digest(_large_mcp_tools(5))
    assert len(canonical) == 5 + 1
    again = pcm.tools_digest(_large_mcp_tools(5))
    assert again == first
    assert len(canonical) == 5 + 1 + 1, "only the list's own digest, over the five remembered ones"
    changed = [*_large_mcp_tools(4), ToolSchema(name="mcp__server__tool_4", description="other", input_schema={})]
    assert pcm.tools_digest(changed) != first
    assert len(canonical) == 5 + 1 + 1 + 1 + 1


def test_a_request_keeps_one_list_per_tool_set_not_per_name() -> None:
    """Two agents of one request may send tools with the same names and other schemas: each is a list of its own.
    The same tools sent again, in a list built afresh from the same schemas (as every turn builds it), are the same
    list."""
    lists = ToolListIds()
    shared_schema = {"type": "object", "properties": {"q": {"type": "string"}}}
    first = [ToolSchema(name="search", description="find", input_schema=shared_schema)]
    other = [ToolSchema(name="search", description="find", input_schema={"type": "object", "properties": {}})]
    worded = [ToolSchema(name="search", description="find records", input_schema=shared_schema)]
    again = [ToolSchema(name="search", description="find", input_schema=shared_schema)]
    assert lists.of(first) == lists.of(again)
    assert lists.of(other) != lists.of(first)
    assert lists.of(worded) != lists.of(first)
    assert pcm.tools_digest(other) != pcm.tools_digest(first)


def test_the_tool_memo_holds_fixed_size_keys_whatever_the_schema_size() -> None:
    """Keyed by a digest of each tool's JSON, so a large schema costs the memo no more than a small one."""
    small = ToolSchema(name="a", description="d", input_schema={})
    large = _large_mcp_tools(1)[0].model_copy(update={"description": "x" * 50_000})
    pcm.tools_digest([small, large])
    keys = list(pcm._TOOL_DIGESTS)  # pyright: ignore[reportPrivateUsage]
    assert len(keys) == 2
    assert {len(key) for key in keys} == {32}


def _counted_digests(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The thread each tool-list digest ran on, in order."""
    threads: list[int] = []
    real = pcm.tools_digest

    def counted(tools: Any) -> str:  # noqa: ANN401
        threads.append(threading.get_ident())
        return real(tools)

    monkeypatch.setattr(pcm, "tools_digest", counted)
    return threads


async def test_the_digest_runs_once_per_tool_list_off_the_loop(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request sends the same list on call after call, through more than one transport (the registry builds one
    per agent), and each call hands over a list of its own: the digest is computed once, on a worker thread."""
    threads = _counted_digests(monkeypatch)
    tools = _large_mcp_tools(50)
    def scripted() -> ScriptedTransport:
        inner = ScriptedTransport().add_text("ok", usage=_usage(900, 100, 50))
        inner._model = MODEL  # pyright: ignore[reportPrivateUsage]
        return inner

    factory = with_usage_reporting(scripted, lambda *_: None, model_calls=_request(conversation_id="conv-1", principal="org:alice"))
    for _ in range(20):
        await factory().complete([UserMessage(content="hi")], list(tools))
        await pcm.SENDERS.idle()
    assert len(threads) == 1, f"the digest ran {len(threads)} times for one tool list"
    assert threads[0] != threading.get_ident(), "the digest ran on the event loop's thread"

    await factory().complete([UserMessage(content="hi")], list(tools[:10]))
    await pcm.SENDERS.idle()
    assert len(threads) == 2, "a different list is a list of its own"


async def test_a_failed_config_read_keeps_the_senders_in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configuration store that is briefly down must not settle the worker on the environment's Redis while the
    others use the stored one: the senders stay in process (the counter undercounts, it never splits)."""
    opened: list[object] = []

    async def open_fleet(_log: object, config: object) -> tuple[object, object]:
        opened.append(config)
        raise AssertionError("bound the environment's Redis")

    class Config:
        async def get_redis_config(self, *, raise_on_error: bool = False) -> dict[str, str]:
            if raise_on_error:
                raise ConnectionError("configuration store down")
            return {"host": "environment-redis"}

    monkeypatch.setattr("app.services.llm_gateway.fleet_redis.open_fleet_redis", open_fleet)
    monkeypatch.setattr(pcm, "shared_prefix_salt", lambda: b"s" * 32)
    monkeypatch.setattr(pcm, "METRICS_BACKEND", object())  # telemetry on: not the no-op backend
    monkeypatch.setattr(pcm, "SENDERS", pcm.SenderQueue())
    monkeypatch.setattr(pcm, "SHARED_PREFIX", pcm.SharedPrefixMatcher())
    warnings: list[str] = []
    log = type("Log", (), {"warning": lambda _self, message, *_a: warnings.append(message)})()
    try:
        await pcm.bind_shared_prefix_store(Config(), log)
    finally:
        pcm.SENDERS.stop()
    assert opened == []
    assert isinstance(pcm.SHARED_PREFIX, pcm.SharedPrefixMatcher)
    assert warnings, "the fallback is said once at start"


async def test_a_call_is_counted_under_the_model_it_was_sent_to(instruments: dict[str, _Instrument]) -> None:
    """A domain agent can send a call to another model than the transport's own: that model is the one counted."""
    inner = ScriptedTransport().add_text("ok", usage=_usage(900, 100, 50))
    inner._model = MODEL  # pyright: ignore[reportPrivateUsage]
    transport = UsageReportingTransport(inner, lambda *_: None, model_calls=_request(conversation_id="conv-m", principal="org:alice"))
    await transport.complete([UserMessage(content="hi")], _TOOLS, model="claude-override-model")
    await pcm.SENDERS.idle()
    assert instruments["PROMPT_TOKENS"].total("main", "claude-override-model", "read") == 900
    assert instruments["PROMPT_TOKENS"].total("main", MODEL, "read") == 0


async def test_nothing_is_kept_while_telemetry_is_off(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the telemetry switch off no telemetry code runs: no gap is kept, no window, no sender queued."""
    monkeypatch.setenv("TELEMETRY_COLLECTION_FLAG", "false")
    await _call("conv-off", "org:alice")
    assert pcm.SENDERS.drains() == 0
    assert instruments["CALLS"].calls == []
    assert pcm.GAPS._last == {}  # pyright: ignore[reportPrivateUsage]
    assert pcm.WINDOW.stats("main", MODEL) is None or pcm.WINDOW.stats("main", MODEL).calls == 0


class _HeldTransport:
    """An inner transport whose one answer waits for ``release``."""

    provider = "anthropic"
    model_name = MODEL
    accepts_output_limit = True

    def __init__(self) -> None:
        self.sent = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, *_args: object, **_kwargs: object) -> Any:  # noqa: ANN401
        self.sent.set()
        await self.release.wait()
        return await ScriptedTransport().add_text("ok", usage=_usage(900, 100, 50)).complete(
            [UserMessage(content="hi")],
        )


async def test_senders_are_matched_in_the_order_calls_start(instruments: dict[str, _Instrument]) -> None:
    """Alice's call with the tool list is still running when Bob's first call sends the same list and ends first:
    Alice had already sent it, so Bob's first call counts."""
    alice_inner = _HeldTransport()
    alice = UsageReportingTransport(
        alice_inner, lambda *_: None, model_calls=_request(conversation_id="conv-alice", principal="org:alice", opening=False),
    )
    bob = UsageReportingTransport(
        ScriptedTransport().add_text("ok", usage=_usage(900, 100, 50)), lambda *_: None, model_calls=_request(conversation_id="conv-bob", principal="org:bob", opening=True),
    )
    bob._inner._model = MODEL  # pyright: ignore[reportPrivateUsage]
    pending = asyncio.create_task(alice.complete([UserMessage(content="hi")], _TOOLS))
    await alice_inner.sent.wait()
    await bob.complete([UserMessage(content="hi")], _TOOLS)
    alice_inner.release.set()
    await pending
    await pcm.SENDERS.idle()
    assert sum(v for _, v in instruments["SHAREABLE_FIRST_CALLS"].calls) == 1


async def test_a_sender_is_scored_by_when_its_call_started_not_when_it_was_drained() -> None:
    """A backlog in the drain must not move a sender: two calls that started inside the five minutes match however late
    the second is recorded, and two that started further apart never do."""
    clock = _Clock()
    matcher = pcm.SharedPrefixMatcher(clock=clock)
    assert await matcher.sender(MODEL, "tools", "org:alice") is False
    clock.now += pcm.SHARED_PREFIX_TTL_S + 100
    # Bob's call started 200 s after Alice's; the drain reached it 100 s past her window.
    assert await matcher.sender(MODEL, "tools", "org:bob", ago=pcm.SHARED_PREFIX_TTL_S - 100) is True


async def test_the_shared_store_scores_a_sender_by_its_call_start_too() -> None:
    server = fakeredis.FakeServer()
    clock = _Clock()
    clock.now = 1_000_000.0
    matcher = pcm.RedisSharedPrefixMatcher(
        lambda: fakeredis.aioredis.FakeRedis(server=server), "ns", b"s" * 32, clock=clock,
    )
    assert await matcher.sender(MODEL, "tools", "org:alice") is False
    clock.now += pcm.SHARED_PREFIX_TTL_S + 100
    assert await matcher.sender(MODEL, "tools", "org:bob", ago=pcm.SHARED_PREFIX_TTL_S - 100) is True


async def test_a_sample_older_than_the_window_is_dropped_not_matched(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _SlowMatcher(0.0)
    senders = _fresh_senders(monkeypatch, store)
    started = time.monotonic()
    monkeypatch.setattr(pcm.time, "monotonic", lambda: started)
    senders.offer(MODEL, _TOOLS, "org:a", first_call=True, provider="p", route="main")
    monkeypatch.setattr(pcm.time, "monotonic", lambda: started + pcm.SHARED_PREFIX_TTL_S + 1)
    dropped = _Instrument()
    monkeypatch.setattr(pcm, "SENDER_SAMPLES_DROPPED", dropped)
    try:
        await senders.idle()
    finally:
        senders.stop()
    assert store.calls == 0
    assert dropped.total("stale") == 1


async def test_nothing_is_kept_without_the_admins_consent(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where recording waits for the admin's Data Collection switch, a switch that is off keeps nothing: no gap, no
    window, no queued sender; the plug-in never reads the request's tool list."""
    monkeypatch.setattr(flag, "COLLECTION_NEEDS_CONSENT", True)
    monkeypatch.setattr(flag._Consent, "given", False)  # pyright: ignore[reportPrivateUsage]
    inner = ScriptedTransport().add_text("ok", usage=_usage(900, 100, 50))
    inner._model = MODEL  # pyright: ignore[reportPrivateUsage]
    transport = UsageReportingTransport(inner, lambda *_: None, model_calls=_request(conversation_id="conv-c", principal="org:alice"))
    read: list[object] = []
    monkeypatch.setattr("app.agents.agent_loop.model_call_events.sent_tools", lambda list_id: read.append(list_id))
    await transport.complete([UserMessage(content="hi")], _TOOLS)
    assert pcm.SENDERS.drains() == 0
    assert instruments["CALLS"].calls == []
    assert pcm.GAPS._last == {}  # pyright: ignore[reportPrivateUsage]
    assert read == []


class _LangChainLike(ScriptedTransport):
    """An inner transport that, like the LangChain one, sends its configured model whatever a call names."""

    @property
    def provider(self) -> str:
        return "langchain"


async def test_a_transport_that_ignores_the_named_model_is_counted_under_its_own(
    instruments: dict[str, _Instrument],
) -> None:
    inner = _LangChainLike().add_text("ok", usage=_usage(900, 100, 50))
    inner._model = MODEL  # pyright: ignore[reportPrivateUsage]
    transport = UsageReportingTransport(inner, lambda *_: None, model_calls=_request(conversation_id="conv-l", principal="org:alice"))
    await transport.complete([UserMessage(content="hi")], _TOOLS, model="claude-override-model")
    await pcm.SENDERS.idle()
    assert instruments["PROMPT_TOKENS"].total("main", MODEL, "read") == 900
    assert instruments["PROMPT_TOKENS"].total("main", "claude-override-model", "read") == 0



def test_the_window_keeps_the_oldest_partial_minute() -> None:
    """A call 59 s into a minute is 3,541 s old an hour after that minute began: still inside the hour."""
    clock = _Clock(now=59.0)
    window = pcm.CacheWindow(clock=clock)
    window.add("main", MODEL, _usage(900, 100, 50), 1.0)
    clock.now = 3_600.0
    stats = window.stats("main", MODEL)
    assert stats is not None
    assert stats.calls == 1


async def test_the_shared_store_keeps_a_pair_while_a_late_sample_can_still_match_it() -> None:
    """Senders are scored by when their calls started, and a sample may reach the store up to the window late: the
    pair's key outlives the window by as much."""
    server = fakeredis.FakeServer()
    client = fakeredis.aioredis.FakeRedis(server=server)
    matcher = pcm.RedisSharedPrefixMatcher(lambda: client, "ns", b"s" * 32, clock=_Clock(now=1_000_000.0))
    await matcher.sender(MODEL, "tools", "org:alice")
    (key,) = await client.keys("*")
    assert await client.pttl(key) > pcm.SHARED_PREFIX_TTL_S * 1000


def _matchers(clock: _Clock) -> list[Any]:
    server = fakeredis.FakeServer()
    client = fakeredis.aioredis.FakeRedis(server=server)
    return [
        pcm.SharedPrefixMatcher(clock=clock),
        pcm.RedisSharedPrefixMatcher(lambda: client, "ns", b"s" * 32, clock=clock),
    ]


@pytest.mark.parametrize("which", [0, 1], ids=["in-process", "redis"])
async def test_a_late_earlier_sample_never_moves_a_sender_back(which: int) -> None:
    """Alice's later send is recorded first; her earlier call's sample arrives after it. Her newer start stays, so Bob,
    who starts within five minutes of that newer call, still matches."""
    clock = _Clock(now=1_000_000.0)
    matcher = _matchers(clock)[which]
    assert await matcher.sender(MODEL, "tools", "org:alice") is False
    assert await matcher.sender(MODEL, "tools", "org:alice", ago=200) is False
    clock.now += 250
    assert await matcher.sender(MODEL, "tools", "org:bob") is True


@pytest.mark.parametrize("which", [0, 1], ids=["in-process", "redis"])
async def test_a_late_sample_matches_only_senders_who_started_before_it(which: int) -> None:
    """Alice's first call started before Bob's; its sample reaches the store after his. Bob had not sent the list when
    Alice's call started, so it is not a match for her."""
    clock = _Clock(now=1_000_000.0)
    matcher = _matchers(clock)[which]
    assert await matcher.sender(MODEL, "tools", "org:bob") is False
    assert await matcher.sender(MODEL, "tools", "org:alice", ago=100) is False


@pytest.mark.parametrize("which", [0, 1], ids=["in-process", "redis"])
async def test_a_late_sample_matches_a_sender_who_also_sent_after_it(which: int) -> None:
    """Bob sent the list before Alice's call started and again before its sample arrived: his earlier send is still a
    match for her."""
    clock = _Clock(now=1_000_000.0)
    matcher = _matchers(clock)[which]
    assert await matcher.sender(MODEL, "tools", "org:bob") is False
    clock.now += 400
    assert await matcher.sender(MODEL, "tools", "org:bob") is False
    assert await matcher.sender(MODEL, "tools", "org:alice", ago=300) is True


@pytest.mark.parametrize("which", [0, 1], ids=["in-process", "redis"])
async def test_a_later_sample_prunes_no_sender_an_earlier_one_still_needs(which: int) -> None:
    """Carol's call started 400 s after Alice's and is recorded first; Bob's started 100 s after Alice's and arrives
    next. Alice is within Bob's five minutes, so Carol's record must not have dropped her."""
    clock = _Clock(now=1_000_000.0)
    matcher = _matchers(clock)[which]
    assert await matcher.sender(MODEL, "tools", "org:alice") is False
    clock.now += 400
    assert await matcher.sender(MODEL, "tools", "org:carol") is False
    assert await matcher.sender(MODEL, "tools", "org:bob", ago=300) is True


async def test_consent_withdrawn_while_the_list_is_hashed_records_no_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _SlowMatcher(0.0)
    senders = _fresh_senders(monkeypatch, store)
    monkeypatch.setattr(flag, "COLLECTION_NEEDS_CONSENT", True)
    real = pcm.tools_digest

    def withdrawn(tools: Any) -> str:  # noqa: ANN401
        flag._Consent.given = False  # pyright: ignore[reportPrivateUsage]
        return real(tools)

    monkeypatch.setattr(pcm, "tools_digest", withdrawn)
    senders.offer(MODEL, _TOOLS, "org:a", first_call=True, provider="p", route="main")
    try:
        await senders.idle()
    finally:
        senders.stop()
    assert store.calls == 0


async def test_a_sample_that_ages_past_the_window_while_hashed_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _SlowMatcher(0.0)
    senders = _fresh_senders(monkeypatch, store)
    now = [time.monotonic()]
    monkeypatch.setattr(pcm.time, "monotonic", lambda: now[0])
    real = pcm.tools_digest

    def slow(tools: Any) -> str:  # noqa: ANN401
        now[0] += pcm.SHARED_PREFIX_TTL_S + 1
        return real(tools)

    monkeypatch.setattr(pcm, "tools_digest", slow)
    dropped = _Instrument()
    monkeypatch.setattr(pcm, "SENDER_SAMPLES_DROPPED", dropped)
    senders.offer(MODEL, _TOOLS, "org:a", first_call=True, provider="p", route="main")
    try:
        await senders.idle()
    finally:
        senders.stop()
    assert store.calls == 0
    assert dropped.total("stale") == 1


async def test_a_request_makes_one_first_call_whatever_the_gap_cache_forgets(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gap cache is bounded: a conversation evicted from it mid-request must not make a later main call of the
    request its first call again."""
    monkeypatch.setattr(pcm, "GAPS", pcm.ConversationGaps(max_conversations=1))
    first_calls = _offered_first_calls(monkeypatch)
    factory = with_usage_reporting(
        ScriptedTransport, lambda *_: None, model_calls=_request(conversation_id="conv-new", principal="org:alice", opening=True),
    )
    factory()._started(_TOOLS, MODEL)  # pyright: ignore[reportPrivateUsage]
    pcm.GAPS.gap("conv-other", "main")  # evicts conv-new
    factory()._started(_TOOLS, MODEL)  # pyright: ignore[reportPrivateUsage]
    assert first_calls == [True, False]


def test_the_same_schema_parts_under_other_keys_are_another_list() -> None:
    lists = ToolListIds()
    part = {"q": {"type": "string"}}
    named = [ToolSchema(name="s", description="d", input_schema={"properties": part})]
    patterned = [ToolSchema(name="s", description="d", input_schema={"patternProperties": part})]
    assert lists.of(named) != lists.of(patterned)


@pytest.mark.parametrize("which", [0, 1], ids=["in-process", "redis"])
async def test_the_matcher_agrees_with_every_start_kept(which: int) -> None:
    """Random senders, each sample up to one window late: the matcher answers as a full history of every start would
    (another person started in the five minutes before this call started)."""
    seed = random.randrange(2**32)
    rng = random.Random(seed)
    clock = _Clock(now=1_000_000.0)
    matcher = _matchers(clock)[which]
    window = int(pcm.SHARED_PREFIX_TTL_S)
    starts: list[tuple[str, float]] = []
    for _ in range(300):
        clock.now += rng.randrange(0, 120)
        ago, who = rng.randrange(0, window + 1), f"org:p{rng.randrange(4)}"
        start = clock.now - ago
        expected = any(w != who and start - window <= s <= start for w, s in starts)
        assert await matcher.sender(MODEL, "tools", who, ago=ago) is expected, f"seed {seed}"
        starts.append((who, start))


async def test_a_request_makes_one_first_call_across_both_registrations(
    instruments: dict[str, _Instrument], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request registers its model twice (LangChain and the provider's SDK), each with its own factory: a main call
    through the second after the gap cache forgot the conversation is still not the request's first."""
    monkeypatch.setattr(pcm, "GAPS", pcm.ConversationGaps(max_conversations=1))
    first_calls = _offered_first_calls(monkeypatch)
    request = _request(conversation_id="conv-new", principal="org:alice", opening=True)
    langchain = with_usage_reporting(ScriptedTransport, lambda *_: None, model_calls=request)
    direct = with_usage_reporting(ScriptedTransport, lambda *_: None, model_calls=request)
    langchain()._started(_TOOLS, MODEL)  # pyright: ignore[reportPrivateUsage]
    pcm.GAPS.gap("conv-other", "main")  # evicts conv-new
    direct()._started(_TOOLS, MODEL)  # pyright: ignore[reportPrivateUsage]
    assert first_calls == [True, False]


async def test_an_mcp_tool_list_rebuilt_each_turn_costs_only_lookups_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """``McpToolAdapter.to_schema()`` hands each turn its own deep copy, so the request memo cannot tell the lists
    apart by identity: each turn's list is digested again, in a worker thread, and each tool's canonical digest is a
    memo hit after the first turn."""
    from app.agents.agent_loop.mcp_access import ResolvedMCPServer
    from app.agents.agent_loop.mcp_tool_adapter import MCPToolAdapter
    from app.agents.mcp.models import MCPToolInfo

    server = ResolvedMCPServer(
        instance_id="inst-1", name="srv", display_name="srv", instance={"authMode": "none"}, auth={}, owner_id="u",
        attached_tools=None,
    )
    info = MCPToolInfo(
        name="lookup", namespaced_name="mcp_srv_lookup", description="d", input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
    )
    adapter = MCPToolAdapter(server, info, None)  # type: ignore[arg-type]
    first, second = adapter.to_schema(), adapter.to_schema()
    assert first.input_schema is not second.input_schema
    canonical: list[object] = []
    real = pcm.canonical_sha256

    def counted(value: object) -> str:
        canonical.append(value)
        return real(value)

    monkeypatch.setattr(pcm, "canonical_sha256", counted)
    assert pcm.tools_digest([first]) == pcm.tools_digest([second])
    assert len(canonical) == 1 + 1 + 1, "the tool once, then only each list's digest over the remembered one"


def _offered_first_calls(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether each sender the start handler queues is a conversation's first call, in order."""
    offered: list[bool] = []

    class _Senders:
        def offer(self, *_args: object, first_call: bool, **_kwargs: object) -> None:
            offered.append(first_call)

    monkeypatch.setattr(pcm, "SENDERS", _Senders())
    return offered


def test_the_plugin_listens_to_both_model_call_events_with_their_catalogued_fields() -> None:
    """The handlers run inside ``emit``, which swallows what they raise: a field they read that the event does not
    carry would only stop the counting, silently."""
    from app.platform_events import catalog

    handlers = listeners.handlers()
    for name, handler in _EVENTS.items():
        assert handlers[name] is handler, name
        payload = dict.fromkeys(catalog.EVENTS[name].fields, 0)
        handler(name, {**payload, "source": "main", "provider": "p", "model": MODEL, "cache_reported": True})
