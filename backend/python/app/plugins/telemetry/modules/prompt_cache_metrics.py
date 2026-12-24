"""Prompt-cache metrics per route, for the operators of this install, from the agent loop's model-call events
(``agent.model_call.started`` and ``agent.model_call.finished``, ``app.agents.agent_loop.model_call_events``).

- Token counters per (route, model): cache reads, writes, the part of the writes kept for an hour, uncached prompt
  tokens, and the prompt's cost in input-price tokens. Counters add across workers, so a dashboard divides them:
  hit rate = read / (read + write + uncached); write/read; cost multiple = cost / (read + write + uncached).
- The same sums over the last hour, kept in process per (route, model) (``WINDOW.stats``), for a caller that decides
  from them without a metrics store.
- The start-to-start gap between consecutive calls of one route in one conversation, as a histogram whose buckets
  bracket the 5-minute and 1-hour cache lifetimes. Gaps longer than a day are not observed.
- The first calls of a new conversation, on a model with explicit cache breakpoints, whose tool list another person
  sent to the same model in the last five minutes (on any call of theirs). It is a bound on what a cache entry shared
  across people could serve: no tool list is known to be shareable yet, so every match is ``tool_set="unlisted"``.
  With Redis bound (``bind_shared_prefix_store``) the senders are matched across workers; without it, within this
  process only, which undercounts. Senders are recorded in the background (``SENDERS``), never on a call's path: a
  sample that finds the queue full or the store failing is dropped and counted.

These families stay on the install: the pusher leaves every series named with ``backend.LOCAL_ONLY_PREFIXES`` out of the
telemetry it sends. Labels are routes (the usage source before ``:``), model and provider names and closed enums,
never an id. Conversation ids and people are held only as salted digests. A person matches for five minutes after
their call started. How long a digest is held is set by the store, and in process by activity, not by a clock:
- Redis: a pair expires ten minutes after its last write (``RedisSharedPrefixMatcher``).
- In process, people (``SharedPrefixMatcher``): a start becomes stale ten minutes after it (a sample can reach the
  matcher up to five minutes late). Each new sender drops the stale starts of its own pair, and whole pairs at the
  front of the map (least recently sent) until it reaches one that still holds a fresh start, so a stale start in
  another pair stays until that pair is sent again or reaches the front.
- In process, conversations (``ConversationGaps``): a digest becomes stale a day after its last call and is dropped
  when the next gap is recorded, so an idle process keeps it longer.
Both in-process maps are bounded in size, and nothing in them outlives the process.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.plugins.telemetry.backend import METRICS_BACKEND
from app.plugins.telemetry.flag import telemetry_collecting
from harness_core.contracts.canonical_json import canonical_sha256
from harness_core.kernel.budget.pricing import get_pricing
from harness_core.kernel.core.responses import TokenUsage
from harness_core.kernel.core.usage_source import MAIN_SOURCE
from harness_core.models.transports.prompt_cache import explicit_breakpoints

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from harness_core.kernel.core.tool_schema import ToolSchema

logger = logging.getLogger(__name__)

# model, tools, principal, first call, provider, route, and when the call started (``time.monotonic``).
_Sample = tuple[str, "ToolList", str, bool, str, str, float]

WINDOW_S = 3_600.0
GAP_KEEP_S = 86_400.0
SHARED_PREFIX_TTL_S = 300.0
MAX_SENDERS = 64
# A sender's starts are kept per bucket as wide as the window, as the earliest and the latest start in each: a sample's
# window then holds a start of theirs exactly when it holds one of those. Kept for two windows (a sample is matched up
# to one window late), which three buckets cover.
MAX_SENDER_STARTS = 3 * MAX_SENDERS
# Two calls whose recorded starts are this close count as started together: each start is read on its drain, so the
# reading carries a little of the drain's own time.
SAME_START_S = 0.05
REDIS_TIMEOUT_S = 0.25
# Senders are recorded off the call's path: a bounded queue drained in the background, each store call bounded too.
MAX_PENDING_SENDERS = 1_000
SENDER_TIMEOUT_S = 0.5
GAP_BUCKETS_S = (10, 30, 60, 120, 300, 600, 1_800, 3_600, 7_200, 21_600, 86_400)
# Digests of tool lists that may one day be cached for everyone (bound unconditionally, constant schemas). None is
# listed yet, so every match counts as "unlisted": an upper bound on that dimension until the list is drawn up.
SHAREABLE_TOOL_SETS: frozenset[str] = frozenset()

PROMPT_TOKENS = METRICS_BACKEND.counter(
    "pipeshub_llm_cache_prompt_tokens_total",
    "Prompt tokens of model calls whose provider reported its cache counts, by route, model and kind "
    "(read, write, write_1h: the part of write kept for an hour, uncached)",
    ["route", "model", "kind"],
)
COST_TOKENS = METRICS_BACKEND.counter(
    "pipeshub_llm_cache_input_cost_tokens_total",
    "What those prompts cost, in input-price tokens (equal to their prompt tokens with no caching), by route and model",
    ["route", "model"],
)
CALLS = METRICS_BACKEND.counter(
    "pipeshub_llm_cache_calls_total", "Model calls, by whether the provider reported its cache counts",
    ["route", "model", "reported"],
)
CALL_GAP = METRICS_BACKEND.histogram(
    "pipeshub_llm_call_gap_seconds",
    "Seconds between the starts of consecutive calls of one route in one conversation",
    ["route"], GAP_BUCKETS_S,
)
SHAREABLE_FIRST_CALLS = METRICS_BACKEND.counter(
    "pipeshub_llm_cache_shareable_first_calls_total",
    "First calls of a conversation whose tool list another person sent to the same model in the last five minutes; "
    "a bound (no tool list is listed as shareable yet), per worker unless Redis is bound",
    ["provider", "model", "route", "tool_set"],
)


SENDER_SAMPLES_DROPPED = METRICS_BACKEND.counter(
    "pipeshub_llm_cache_sender_samples_dropped_total",
    "Sender samples for the shareable-first-calls count that were dropped, by reason (queue_full, stale, failed)",
    ["reason"],
)


def route_label(source: str) -> str:
    """``sub_agent:<name>`` and ``single_shot:<name>`` carry an agent's name: the label keeps the kind only."""
    return source.split(":", 1)[0]


def explicit_cache_model(model: str) -> bool:
    """Models whose caches are written at markers the request places (Claude anywhere, GPT-5.6 and later).

    shortcut: by name, so a Bedrock model other than Claude that takes cache points is not counted; pass the provider
    family from the factory if that matters."""
    return "claude" in model.lower() or explicit_breakpoints(model)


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
            # Minute precision: a minute any part of which is inside the hour is kept whole.
            for minute in [m for m in minutes if m < oldest]:
                del minutes[minute]
        return minutes

    def add(self, route: str, model: str, usage: TokenUsage, multiple: float | None) -> None:
        if not usage.cache_known or not usage.input_tokens:
            return
        key = (route, model)
        minutes = self._live(key) or {}
        total = minutes.setdefault(int(self._clock() // 60), [0.0] * 6)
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


def _digest(salt: bytes, value: str) -> str:
    return hmac.new(salt, value.encode(), hashlib.sha256).hexdigest()[:32]


def _drop_older(entries: OrderedDict[str, float], now: float, keep_s: float) -> None:
    """``entries`` is ordered by last touch, so the stale ones are at the front."""
    while entries:
        oldest = next(iter(entries.values()))
        if now - oldest <= keep_s:
            return
        entries.popitem(last=False)


class ConversationGaps:
    """When each (conversation, route) last started a call, under a salted digest; only the gap between two starts
    leaves, as an observation. An entry a day old is dropped by the next recorded gap, so an idle process keeps it
    longer.

    shortcut: per process; a conversation evicted (``max_conversations``), or served by another worker, starts again
    with no gap, which undercounts gaps under heavy load. Upgrade to a shared store if the long-gap share matters."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, max_conversations: int = 10_000) -> None:
        self._clock = clock
        self._max = max_conversations
        self._salt = os.urandom(16)
        self._last: OrderedDict[str, float] = OrderedDict()

    def gap(self, conversation_id: str, route: str, *, at: float | None = None) -> float | None:
        """Record a start at ``at`` (this object's clock) and return the seconds since the previous start, if any."""
        now = self._clock() if at is None else at
        _drop_older(self._last, now, GAP_KEEP_S)
        key = _digest(self._salt, f"{conversation_id}\0{route}")
        previous = self._last.pop(key, None)
        # A call that started before the last recorded one (concurrent calls) keeps the later start.
        self._last[key] = now if previous is None else max(previous, now)
        while len(self._last) > self._max:
            self._last.popitem(last=False)
        return None if previous is None or now < previous else now - previous


# Each tool's canonical digest, by a SHA-256 of the tool's own JSON: a tool list is mostly the same tools from request
# to request, and the canonical form costs about 0.15 ms of CPU a tool, under the GIL. Keys and values have a fixed
# size (32 bytes and 64 characters), so the bound below holds the memo under 1 MB whatever the schemas weigh.
_TOOL_DIGESTS: OrderedDict[bytes, str] = OrderedDict()
_TOOL_DIGESTS_MAX = 4_096
_TOOL_DIGESTS_LOCK = threading.Lock()


def _tool_digest(tool: ToolSchema) -> str:
    # The key is only a lookup: the same content in another key order is a miss, which digests to the same value.
    key = hashlib.sha256(tool.model_dump_json().encode()).digest()
    with _TOOL_DIGESTS_LOCK:
        found = _TOOL_DIGESTS.get(key)
        if found is not None:
            _TOOL_DIGESTS.move_to_end(key)
            return found
    found = canonical_sha256(tool.model_dump(mode="json"))
    with _TOOL_DIGESTS_LOCK:
        _TOOL_DIGESTS[key] = found
        while len(_TOOL_DIGESTS) > _TOOL_DIGESTS_MAX:
            _TOOL_DIGESTS.popitem(last=False)
    return found


def tools_digest(tools: Iterable[ToolSchema]) -> str:
    """The tool list in order, as the request sends it: the same schemas give the same wire bytes per provider. A
    digest of each tool's canonical digest, so a tool seen before costs a lookup."""
    return canonical_sha256([_tool_digest(tool) for tool in tools])


class SharedPrefixMatcher:
    """Who sent each (model, tool list), in this process, as digests under a random salt that no other process has.
    Starts are kept for two windows, since a sample is matched up to one window after its call started, and pruned by
    the next sender, so an idle process may hold them longer; never more than ``max_keys`` pairs, and nothing outlives
    the process."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, max_keys: int = 1_024) -> None:
        self._clock = clock
        self._max_keys = max_keys
        self._salt = os.urandom(16)
        # pair -> (sender, bucket) -> (earliest, latest) start in that bucket
        self._senders: OrderedDict[str, OrderedDict[tuple[str, int], tuple[float, float]]] = OrderedDict()

    async def sender(self, model: str, tool_digest: str, principal: str, *, ago: float = 0.0) -> bool:
        """Record ``principal`` as a sender; True when someone else sent the same pair in the five minutes before this
        call started. ``ago``: how long before now the call started, so a backlog in the drain moves no sender in
        time."""
        drained = self._clock()
        start = drained - ago
        # Pruned by the drain's clock, not this sample's start: a sample still queued may need what a later one drops.
        kept_from = drained - 2 * SHARED_PREFIX_TTL_S
        while self._senders:
            if any(latest >= kept_from for _earliest, latest in next(iter(self._senders.values())).values()):
                break
            self._senders.popitem(last=False)
        key = _digest(self._salt, f"{model}\0{tool_digest}")
        me = _digest(self._salt, principal)
        senders = self._senders.pop(key, OrderedDict())
        for old in [s for s, (_earliest, latest) in senders.items() if latest < kept_from]:
            del senders[old]
        low, high = start - SHARED_PREFIX_TTL_S, start + SAME_START_S
        another = any(
            who != me and (low <= earliest <= high or low <= latest <= high)
            for (who, _bucket), (earliest, latest) in senders.items()
        )
        mine = (me, int(start // SHARED_PREFIX_TTL_S))
        earliest, latest = senders.pop(mine, (start, start))
        senders[mine] = (min(earliest, start), max(latest, start))
        while len(senders) > MAX_SENDER_STARTS:
            senders.popitem(last=False)
        self._senders[key] = senders
        while len(self._senders) > self._max_keys:
            self._senders.popitem(last=False)
        return another


class RedisSharedPrefixMatcher:
    """The same, across the workers of the install: one sorted set per pair in Redis, members a salted digest of each
    sender with a bucket and its edge, scored by the earliest and the latest start in that bucket."""

    def __init__(
        self, client: Callable[[], Any], namespace: str, salt: bytes, *, clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._namespace = namespace
        self._salt = salt
        self._clock = clock

    async def sender(self, model: str, tool_digest: str, principal: str, *, ago: float = 0.0) -> bool:
        drained_ms = int(self._clock() * 1000)
        start_ms = drained_ms - int(ago * 1000)
        ttl_ms = int(SHARED_PREFIX_TTL_S * 1000)
        bucket = start_ms // ttl_ms
        pair = "prompt-cache:senders:" + _digest(self._salt, f"{model}\0{tool_digest}")
        key = f"{self._namespace}:{pair}" if self._namespace else pair
        me = _digest(self._salt, principal)
        # No MULTI: a cluster client takes none, and two senders racing at the same millisecond only miss each other.
        pipe = self._client().pipeline(transaction=False)
        # Pruned by the drain's clock, not this sample's start: a sample still queued may need what a later one drops.
        pipe.zremrangebyscore(key, "-inf", f"({drained_ms - 2 * ttl_ms}")
        # Only someone who had sent the list when this call started, within the five minutes before it.
        pipe.zrangebyscore(key, start_ms - ttl_ms, start_ms + int(SAME_START_S * 1000))
        pipe.zadd(key, {f"{me}:{bucket}:lo": start_ms}, lt=True)
        pipe.zadd(key, {f"{me}:{bucket}:hi": start_ms}, gt=True)
        pipe.zremrangebyrank(key, 0, -(2 * MAX_SENDER_STARTS + 1))
        # Twice the window: senders are scored by when their calls started, and a sample reaches the store up to the
        # window late (older ones are dropped), so a pair must outlive its last write by that much to still match.
        pipe.pexpire(key, 2 * ttl_ms)
        results = await asyncio.wait_for(pipe.execute(), REDIS_TIMEOUT_S)
        members = [m.decode() if isinstance(m, bytes) else str(m) for m in results[1] or ()]
        return any(m.split(":", 1)[0] != me for m in members)


# Each announced list's digest, by its id (ids are never reused in a process), so a request that sends one list call
# after call has it digested once. Fixed-size entries: the bound holds the memo under 100 KB.
_LIST_DIGESTS: OrderedDict[int, str] = OrderedDict()
_LIST_DIGESTS_MAX = 1_024
_LIST_DIGESTS_LOCK = threading.Lock()


def _known_digest(list_id: int | None) -> str | None:
    if list_id is None:
        return None
    with _LIST_DIGESTS_LOCK:
        found = _LIST_DIGESTS.get(list_id)
        if found is not None:
            _LIST_DIGESTS.move_to_end(list_id)
        return found


def _remember_digest(list_id: int | None, digest: str) -> None:
    if list_id is None:
        return
    with _LIST_DIGESTS_LOCK:
        _LIST_DIGESTS[list_id] = digest
        while len(_LIST_DIGESTS) > _LIST_DIGESTS_MAX:
            _LIST_DIGESTS.popitem(last=False)


class ToolList:
    """A tool list as one call sent it, under the id its request gave it; its digest is computed by the drain, off the
    event loop, once per id."""

    __slots__ = ("digest", "list_id", "tools")

    def __init__(self, tools: Iterable[ToolSchema], list_id: int | None = None) -> None:
        self.tools = tuple(tools)
        self.list_id = list_id
        self.digest: str | None = _known_digest(list_id)

    def __len__(self) -> int:
        return len(self.tools)


def _skipped(started: float) -> bool:
    """A sample older than the window it would be matched in (scoring it would place it wrongly; counted), or one
    queued before the admin turned collection off."""
    if time.monotonic() - started > SHARED_PREFIX_TTL_S:
        SENDER_SAMPLES_DROPPED.inc("stale")
        return True
    return not telemetry_collecting()


class SenderQueue:
    """Records senders in the background, so a model call never waits for the sender store, nor for hashing its tool
    list (done in a worker thread). One queue and one drain per event loop, held weakly so a loop that ends takes its
    own. A sample that finds the queue full, or whose store call fails or outlasts ``SENDER_TIMEOUT_S``, is dropped and
    counted; nothing raises. Once stopped, offers are ignored until the store is bound again."""

    def __init__(self) -> None:
        self._drains: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, tuple[asyncio.Queue[_Sample], asyncio.Task[None]]
        ] = weakref.WeakKeyDictionary()
        self._stopped = False

    def offer(
        self, model: str, tools: ToolList | Sequence[ToolSchema], principal: str, *, first_call: bool, provider: str,
        route: str,
    ) -> None:
        if self._stopped:
            return
        loop = asyncio.get_running_loop()
        drain = self._drains.get(loop)
        if drain is None or drain[1].done():
            from app.core.org_context import spawn_detached

            queue: asyncio.Queue[_Sample] = asyncio.Queue(maxsize=MAX_PENDING_SENDERS)
            drain = (queue, spawn_detached(self._drain(queue), name="prompt-cache-senders"))
            self._drains[loop] = drain
        try:
            listed = tools if isinstance(tools, ToolList) else ToolList(tools)
            drain[0].put_nowait((model, listed, principal, first_call, provider, route, time.monotonic()))
        except asyncio.QueueFull:
            SENDER_SAMPLES_DROPPED.inc("queue_full")

    @staticmethod
    async def _drain(queue: asyncio.Queue[_Sample]) -> None:
        while True:
            model, tools, principal, first_call, provider, route, started = await queue.get()
            try:
                if _skipped(started):
                    continue
                if tools.digest is None:
                    tools.digest = _known_digest(tools.list_id) or await asyncio.to_thread(tools_digest, tools.tools)
                    _remember_digest(tools.list_id, tools.digest)
                    # Checked again: the digest took time, in which the sample aged and consent may have been withdrawn.
                    if _skipped(started):
                        continue
                digest = tools.digest
                ago = max(0.0, time.monotonic() - started)
                another = await asyncio.wait_for(SHARED_PREFIX.sender(model, digest, principal, ago=ago), SENDER_TIMEOUT_S)
                if another and first_call:
                    listed = "listed" if digest in SHAREABLE_TOOL_SETS else "unlisted"
                    SHAREABLE_FIRST_CALLS.inc(provider, model, route, listed)
            except Exception:
                SENDER_SAMPLES_DROPPED.inc("failed")
            finally:
                queue.task_done()

    async def idle(self) -> None:
        """Every sample offered on this loop so far has been recorded or dropped."""
        drain = self._drains.get(asyncio.get_running_loop())
        if drain is not None:
            await drain[0].join()

    def drains(self) -> int:
        """Live drain tasks, across loops."""
        return sum(1 for _queue, task in self._drains.values() if not task.done())

    def start(self) -> None:
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True
        for _queue, task in list(self._drains.values()):
            task.cancel()
        self._drains.clear()


WINDOW = CacheWindow()
GAPS = ConversationGaps()
SHARED_PREFIX: SharedPrefixMatcher | RedisSharedPrefixMatcher = SharedPrefixMatcher()
SENDERS = SenderQueue()
_store_registry: Any = None


def shared_prefix_salt() -> bytes:
    """The install's salt for the digests Redis holds: every worker must compute the same one."""
    from harness_core.security.derived_keys import derive_purpose_key

    return hmac.new(derive_purpose_key("prompt-cache-key"), b"prompt-cache-telemetry/senders/v1", hashlib.sha256).digest()


async def bind_shared_prefix_store(config_service: Any, log: Any) -> None:  # noqa: ANN401 - ConfigurationService, logger
    """Match senders across workers through the install's Redis. Kept per process (and said so in the counter's help)
    when telemetry is off, or Redis or the install secret cannot be read: the counter then undercounts."""
    global SHARED_PREFIX, _store_registry  # noqa: PLW0603 - one store per process, bound at start-up
    from app.plugins.telemetry.backend import NoopBackend

    SENDERS.start()
    if isinstance(METRICS_BACKEND, NoopBackend):
        return
    try:
        from app.services.llm_gateway.fleet_redis import (
            fleet_redis_config,
            open_fleet_redis,
        )

        salt = shared_prefix_salt()
        # A configuration store briefly down must not settle this worker on the environment's Redis.
        fleet, registry = await open_fleet_redis(log, await fleet_redis_config(config_service, raise_on_error=True))
    except Exception:
        log.warning("prompt-cache senders are matched in this process only: Redis or the install secret is unavailable")
        return
    SHARED_PREFIX = RedisSharedPrefixMatcher(fleet.client, fleet.namespace, salt)
    _store_registry = registry



async def close_shared_prefix_store() -> None:
    global SHARED_PREFIX, _store_registry  # noqa: PLW0603
    SENDERS.stop()
    registry, _store_registry = _store_registry, None
    SHARED_PREFIX = SharedPrefixMatcher()
    if registry is not None:
        await registry.aclose()


def call_started(_name: str, payload: Mapping[str, Any]) -> None:
    """``agent.model_call.started``: observes the gap since the previous start of the call's route in its conversation,
    and queues the sender of a main call that carries tools, so senders are matched in the order calls start, not the
    order they end. The list is read now, while the request holds it; it is digested in the background. Never waits
    for a store."""
    if not telemetry_collecting():
        return
    route = route_label(payload["source"])
    conversation_id = payload.get("conversation_id")
    first_call = False
    if conversation_id:
        gap = GAPS.gap(conversation_id, route, at=time.monotonic())
        if gap is not None:
            CALL_GAP.observe(route, value=gap)
        first_call = gap is None and bool(payload.get("new_conversation")) and route == MAIN_SOURCE
    model = payload.get("model") or "unknown"
    principal = payload.get("principal_key")
    list_id = payload.get("tool_list_id")
    # Every main call that carries the tools registers its sender, so a colleague's call mid-conversation counts.
    if route != MAIN_SOURCE or list_id is None or not principal or not explicit_cache_model(model):
        return
    # Imported here: every service loads this plug-in, and one that makes no agent call must not load the agents.
    from app.agents.agent_loop.model_call_events import sent_tools

    tools = sent_tools(list_id)
    if tools:
        SENDERS.offer(
            model, ToolList(tools, list_id), principal, first_call=first_call, provider=payload["provider"], route=route,
        )


def call_finished(_name: str, payload: Mapping[str, Any]) -> None:
    """``agent.model_call.finished``: the cache counts the provider reported for one call."""
    if not telemetry_collecting():
        return
    usage = TokenUsage(
        input_tokens=payload["tokens_in"] or 0,
        cache_read_tokens=payload["cache_read_tokens"],
        cache_write_tokens=payload["cache_write_tokens"],
        cache_write_1h_tokens=payload["cache_write_1h_tokens"],
        cache_reported=payload["cache_reported"],
    )
    record_call(source=payload["source"], provider=payload["provider"], model=payload["model"], usage=usage)


def record_call(*, source: str, provider: str, model: str, usage: TokenUsage) -> None:
    """One finished model call: its cache counts, per route and model."""
    if not telemetry_collecting():
        return
    route = route_label(source)
    model = model or "unknown"
    CALLS.inc(route, model, "true" if usage.cache_known else "false")
    if usage.cache_known and usage.input_tokens:
        multiple = get_pricing(model, prompt_tokens=usage.input_tokens).input_cost_multiple(usage)
        for kind, tokens in (
            ("read", usage.cache_read_tokens), ("write", usage.cache_write_tokens),
            ("write_1h", usage.cache_write_1h_tokens), ("uncached", usage.uncached_input_tokens),
        ):
            PROMPT_TOKENS.inc(route, model, kind, value=tokens)
        if multiple is not None:
            COST_TOKENS.inc(route, model, value=multiple * usage.input_tokens)
        WINDOW.add(route, model, usage, multiple)


__all__ = [
    "CacheStats",
    "CacheWindow",
    "ConversationGaps",
    "RedisSharedPrefixMatcher",
    "SenderQueue",
    "SharedPrefixMatcher",
    "ToolList",
    "bind_shared_prefix_store",
    "call_finished",
    "call_started",
    "close_shared_prefix_store",
    "record_call",
    "route_label",
    "tools_digest",
]
