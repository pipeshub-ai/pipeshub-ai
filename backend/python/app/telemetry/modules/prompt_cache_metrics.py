"""Prompt-cache metrics per route, for operators.

- A rolling one-hour window per (route, model), kept in process so a caller can read it without a metrics store
  (``WINDOW.stats``), and exported as gauges: the hit rate (reads over the whole prompt, ``TokenUsage.cache_hit_rate``
  summed over the window), the write/read ratio and the input cost as a multiple of no caching.
- The start-to-start gap between consecutive calls of one route in one conversation, as a histogram whose buckets
  bracket the 5-minute and 1-hour cache lifetimes.
- The first calls of a new conversation, on a model with explicit cache breakpoints, whose tool list another person
  sent to the same model in the last five minutes: the calls a cache entry shared across people could have served.

Labels are routes (the part of the usage source before ``:``), model and provider names and closed enums: never an
id. A conversation's last start and the people who sent a tool list stay in process only, bounded, as salted digests
that expire. Calls whose provider reported no cache counts are counted but left out of the ratios.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.telemetry.backend import METRICS_BACKEND
from harness_core.kernel.budget.pricing import get_pricing
from harness_core.kernel.core.usage_source import MAIN_SOURCE
from harness_core.models.transports.prompt_cache import explicit_breakpoints

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from harness_core.kernel.core.responses import TokenUsage
    from harness_core.kernel.core.tool_schema import ToolSchema

WINDOW_S = 3_600.0
SHARED_PREFIX_TTL_S = 300.0
GAP_BUCKETS_S = (10, 30, 60, 120, 300, 600, 1_800, 3_600, 7_200, 21_600, 86_400)
# Digests of tool lists that may one day be cached for everyone (bound unconditionally, constant schemas). None is
# listed yet, so every match counts as "unlisted": an upper bound until the list is drawn up.
SHAREABLE_TOOL_SETS: frozenset[str] = frozenset()

HIT_RATIO = METRICS_BACKEND.gauge(
    "pipeshub_llm_cache_hit_ratio", "Cache reads over all prompt tokens, last hour, by route and model", ["route", "model"],
)
WRITE_READ_RATIO = METRICS_BACKEND.gauge(
    "pipeshub_llm_cache_write_read_ratio", "Cache writes over cache reads, last hour, by route and model", ["route", "model"],
)
INPUT_COST_MULTIPLE = METRICS_BACKEND.gauge(
    "pipeshub_llm_cache_input_cost_multiple",
    "Prompt cost as a multiple of the same prompts without caching, last hour, by route and model",
    ["route", "model"],
)
CALLS = METRICS_BACKEND.counter(
    "pipeshub_llm_cache_calls_total", "Model calls, by whether the provider reported its cache counts",
    ["route", "model", "reported"],
)
CALL_GAP = METRICS_BACKEND.histogram(
    "pipeshub_llm_call_gap_seconds", "Seconds between the starts of consecutive calls of one route in one conversation",
    ["route"], GAP_BUCKETS_S,
)
SHAREABLE_FIRST_CALLS = METRICS_BACKEND.counter(
    "pipeshub_llm_cache_shareable_first_calls_total",
    "First calls of a conversation whose tool list another person sent to the same model in the last five minutes",
    ["provider", "model", "route", "tool_set"],
)


def route_label(source: str) -> str:
    """``sub_agent:<name>`` and ``single_shot:<name>`` carry an agent's name: the label keeps the kind only."""
    return source.split(":", 1)[0]


@dataclass(frozen=True, slots=True)
class CacheStats:
    calls: int
    hit_rate: float
    write_read_ratio: float | None
    input_cost_multiple: float | None


class CacheWindow:
    """Sums per minute over the last hour per (route, model); the least recently used key goes past ``max_keys``.

    Totals are summed, then divided once, so a large prompt weighs as much as its tokens."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, max_keys: int = 256) -> None:
        self._clock = clock
        self._max_keys = max_keys
        # minute -> [calls, prompt, read, write, cost in input-price tokens, calls without a price]
        self._keys: OrderedDict[tuple[str, str], dict[int, list[float]]] = OrderedDict()

    def _live(self, key: tuple[str, str]) -> dict[int, list[float]] | None:
        minutes = self._keys.get(key)
        if minutes is not None:
            oldest = int((self._clock() - WINDOW_S) // 60)
            for minute in [m for m in minutes if m <= oldest]:
                del minutes[minute]
        return minutes

    def add(self, route: str, model: str, usage: TokenUsage) -> None:
        if not usage.cache_known or not usage.input_tokens:
            return
        key = (route, model)
        minutes = self._live(key) or {}
        total = minutes.setdefault(int(self._clock() // 60), [0.0] * 6)
        multiple = get_pricing(model).input_cost_multiple(usage)
        for i, value in enumerate((
            1, usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens,
            (multiple or 0.0) * usage.input_tokens, multiple is None,
        )):
            total[i] += value
        self._keys[key] = minutes
        self._keys.move_to_end(key)
        while len(self._keys) > self._max_keys:
            self._keys.popitem(last=False)

    def stats(self, route: str, model: str) -> CacheStats | None:
        minutes = self._live((route, model))
        if not minutes:
            return None
        calls, prompt, read, write, cost, unpriced = (sum(column) for column in zip(*minutes.values(), strict=True))
        return CacheStats(
            calls=int(calls),
            hit_rate=read / prompt,
            write_read_ratio=write / read if read else None,
            input_cost_multiple=None if unpriced else cost / prompt,
        )


class ConversationGaps:
    """When each (conversation, route) last started a call; only the gap leaves, as an observation.

    shortcut: bounded per process; a conversation evicted, or served by another worker, starts again with no gap,
    which undercounts long gaps under heavy load. Upgrade to a shared store if the long-gap share matters."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, max_conversations: int = 10_000) -> None:
        self._clock = clock
        self._max = max_conversations
        self._last: OrderedDict[tuple[str, str], float] = OrderedDict()

    def gap(self, conversation_id: str, route: str) -> float | None:
        now = self._clock()
        key = (conversation_id, route)
        previous = self._last.pop(key, None)
        self._last[key] = now
        while len(self._last) > self._max:
            self._last.popitem(last=False)
        return None if previous is None else now - previous


def _digest(salt: bytes, value: str) -> str:
    return hmac.new(salt, value.encode(), hashlib.sha256).hexdigest()[:32]


def tools_digest(tools: Iterable[ToolSchema]) -> str:
    """The tool list in order, as the request sends it: the same schemas give the same wire bytes per provider."""
    canonical = json.dumps([tool.model_dump(mode="json") for tool in tools], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class SharedPrefixMatcher:
    """Who sent each (model, tool list) in the last five minutes, as digests under a per-process random salt."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, max_keys: int = 1_024) -> None:
        self._clock = clock
        self._max_keys = max_keys
        self._salt = os.urandom(16)
        self._senders: OrderedDict[str, dict[str, float]] = OrderedDict()

    def seen_from_another(self, model: str, tool_digest: str, principal: str) -> bool:
        now = self._clock()
        key = _digest(self._salt, f"{model}\0{tool_digest}")
        me = _digest(self._salt, principal)
        senders = {p: t for p, t in self._senders.pop(key, {}).items() if now - t <= SHARED_PREFIX_TTL_S}
        another = any(p != me for p in senders)
        senders[me] = now
        self._senders[key] = dict(sorted(senders.items(), key=lambda item: item[1])[-64:])
        while len(self._senders) > self._max_keys:
            self._senders.popitem(last=False)
        return another


WINDOW = CacheWindow()
GAPS = ConversationGaps()
SHARED_PREFIX = SharedPrefixMatcher()


def record_call(
    *, source: str, provider: str, model: str, usage: TokenUsage, conversation_id: str | None = None,
    principal: str | None = None, new_conversation: bool = False, tools: Sequence[ToolSchema] | None = None,
) -> None:
    """One finished model call. ``new_conversation``: the conversation had no earlier turn when this request began."""
    route = route_label(source)
    model = model or "unknown"
    CALLS.inc(route, model, "true" if usage.cache_known else "false")
    WINDOW.add(route, model, usage)
    stats = WINDOW.stats(route, model)
    if stats is not None:
        HIT_RATIO.set(route, model, value=stats.hit_rate)
        if stats.write_read_ratio is not None:
            WRITE_READ_RATIO.set(route, model, value=stats.write_read_ratio)
        if stats.input_cost_multiple is not None:
            INPUT_COST_MULTIPLE.set(route, model, value=stats.input_cost_multiple)
    if not conversation_id:
        return
    gap = GAPS.gap(conversation_id, route)
    if gap is not None:
        CALL_GAP.observe(route, value=gap)
        return
    first_main_call = new_conversation and route == MAIN_SOURCE
    explicit = "claude" in model.lower() or explicit_breakpoints(model)
    if first_main_call and explicit and tools and principal:
        digest = tools_digest(tools)
        if SHARED_PREFIX.seen_from_another(model, digest, principal):
            listed = "listed" if digest in SHAREABLE_TOOL_SETS else "unlisted"
            SHAREABLE_FIRST_CALLS.inc(provider, model, route, listed)


__all__ = [
    "CacheStats",
    "CacheWindow",
    "ConversationGaps",
    "SharedPrefixMatcher",
    "record_call",
    "route_label",
    "tools_digest",
]
