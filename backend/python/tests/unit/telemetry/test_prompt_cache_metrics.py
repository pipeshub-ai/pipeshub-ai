"""Prompt-cache metrics per route: a rolling one-hour window per (route, model), the start-to-start gap between calls
of one conversation as a histogram, and the count of first calls whose tool list another person sent in the last five
minutes.

The window sums tokens and divides once (a mean of per-call ratios weighs a 10-token call like a 100K one). Nothing
here keeps an id, a timestamp per person or any content past the call: gaps are only observed into buckets, people
and tool lists only as salted digests that expire.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.core.responses import TokenUsage
from app.agent_loop_lib.core.tool_schema import ToolSchema
from app.agents.agent_loop.usage_transport import UsageReportingTransport
from app.telemetry.modules import prompt_cache_metrics as pcm
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

MODEL = "claude-opus-5-5"


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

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
    (3_610, 7_800, 1_000, 100, 0),    # the first call is now older than an hour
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


def check_window(window: pcm.CacheWindow, clock: _Clock) -> None:
    for at, read, write, uncached, hour in _TRACE:
        clock.now = 1_000.0 + at
        window.add("main", MODEL, _usage(read, write, uncached, hour))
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
    window.add("main", MODEL, TokenUsage(input_tokens=500))
    assert window.stats("main", MODEL) is None
    for route in ("main", "intent", "auto_compact"):
        window.add(route, MODEL, _usage(10, 0, 10))
    assert window.stats("main", MODEL) is None  # the least recently used key went first
    assert window.stats("auto_compact", MODEL) is not None


def test_mutant_mean_of_ratios_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """A window that weighs every call alike (a mean of per-call ratios) must fail the hand count."""
    add = pcm.CacheWindow.add

    def as_if_every_call_had_1000_tokens(self: pcm.CacheWindow, route: str, model: str, usage: TokenUsage) -> None:
        scale = 1_000 / usage.input_tokens
        add(self, route, model, usage.model_copy(update={
            name: round(getattr(usage, name) * scale)
            for name in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens")
        }))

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


def test_gap_buckets_bracket_the_cache_lifetimes() -> None:
    assert {300, 3_600}.issubset(pcm.GAP_BUCKETS_S)


def test_route_label_drops_the_part_after_the_colon() -> None:
    assert pcm.route_label("sub_agent:research_helper") == "sub_agent"
    assert pcm.route_label("main") == "main"


_TOOLS = [ToolSchema(name="search", description="d", input_schema={"type": "object"})]


def test_shareable_first_call_needs_another_person_within_five_minutes() -> None:
    clock = _Clock()
    matcher = pcm.SharedPrefixMatcher(clock=clock)
    digest = pcm.tools_digest(_TOOLS)
    assert not matcher.seen_from_another(MODEL, digest, "org:alice")
    assert not matcher.seen_from_another(MODEL, digest, "org:alice")  # the same person never counts
    clock.now += 120
    assert matcher.seen_from_another(MODEL, digest, "org:bob")
    assert not matcher.seen_from_another("other-model", digest, "org:carol")
    clock.now += 301
    assert not matcher.seen_from_another(MODEL, digest, "org:carol")  # alice and bob expired
    # Only salted digests are kept: no principal and no tool text.
    held = repr(matcher.__dict__)
    assert "alice" not in held and "bob" not in held and "search" not in held


def test_mutant_matcher_without_expiry_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pcm, "SHARED_PREFIX_TTL_S", float("inf"))
    clock = _Clock()
    matcher = pcm.SharedPrefixMatcher(clock=clock)
    digest = pcm.tools_digest(_TOOLS)
    matcher.seen_from_another(MODEL, digest, "org:alice")
    clock.now += 301
    assert matcher.seen_from_another(MODEL, digest, "org:bob"), "the mutant keeps alice past five minutes"


@pytest.fixture
def instruments(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Instrument]:
    fakes = {name: _Instrument() for name in ("HIT_RATIO", "WRITE_READ_RATIO", "INPUT_COST_MULTIPLE", "CALLS", "CALL_GAP", "SHAREABLE_FIRST_CALLS")}
    for name, fake in fakes.items():
        monkeypatch.setattr(pcm, name, fake)
    clock = _Clock()
    monkeypatch.setattr(pcm, "WINDOW", pcm.CacheWindow(clock=clock))
    monkeypatch.setattr(pcm, "GAPS", pcm.ConversationGaps(clock=clock))
    monkeypatch.setattr(pcm, "SHARED_PREFIX", pcm.SharedPrefixMatcher(clock=clock))
    return fakes


async def _call(conversation: str, principal: str, *, new: bool = True, usage: TokenUsage | None = None) -> None:
    inner = ScriptedTransport().add_text("ok", usage=usage or _usage(900, 100, 50))
    inner._model = MODEL
    transport = UsageReportingTransport(
        inner, lambda *_: None, conversation_id=conversation, principal=principal, new_conversation=new,
    )
    await transport.complete([UserMessage(content="hi")], _TOOLS)


async def test_transport_feeds_the_metrics(instruments: dict[str, _Instrument]) -> None:
    await _call("conv-1", "org:alice")
    await _call("conv-1", "org:alice")
    await _call("conv-2", "org:bob")
    await _call("conv-3", "org:carol", new=False)
    await _call("conv-4", "org:dave", usage=TokenUsage(input_tokens=10))

    [hit_labels] = {labels for labels, _ in instruments["HIT_RATIO"].calls}
    assert hit_labels == ("main", MODEL)
    assert instruments["HIT_RATIO"].calls[-1][1] == pytest.approx(900 / 1_050)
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
