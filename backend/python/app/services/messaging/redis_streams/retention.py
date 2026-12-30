"""Trimming Redis Streams behind their consumers, never ahead of them.

Producers do not cap a stream on write (``XADD MAXLEN`` ignores consumer
progress and silently drops events nobody has read). Instead one replica,
under a Redis leader lease (or, while Redis is full and the lease cannot be created, without it), periodically runs ``XTRIM MINID ~ <safe id>``,
where the safe id is the lowest point any consumer group still needs:

* its oldest pending (delivered, un-acked) entry, or
* its last-delivered id when nothing is pending.

A stream with no consumer group yet has nothing to be behind, so it is capped at
``no_group_maxlen`` entries (``XTRIM MAXLEN ~``), as every stream was before. So is a stream
whose every group is unread (no consumer has joined and the cursor is still ``0-0``), such as
a group made only so another pool's backlog can be measured. A stream longer than
``alert_length``, or a group with no live consumer, logs a warning naming the
group, so a stuck backlog is visible instead of lost (a group that has read, or any group of a stream nobody has read,
is named only once passes have found it without consumers for ``EMPTY_GROUP_GRACE_SECONDS``: a consumer that stops
deletes itself, and a start or restart leaves the group empty for a moment). A stream read by a reader outside
PipesHub may also carry an age limit (``external_stream_max_age_ms``): while no group reads
it, entries older than the limit go as well. Groups are never deleted here (the janitor's
``streamGroups`` task removes abandoned ones).
One ``XTRIM ~`` removes at most its ``LIMIT``, so a pass repeats a stream's call while it hits that cap (see
``StreamRetention.trim_once``), keeping up with any ack rate Redis itself can serve.
Redis older than 6.2 has no ``MINID``: that is logged once and trimming stops.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from redis.exceptions import ResponseError

from app.services.messaging.config import MessageBrokerType, Topic
from app.services.redis.lease_outcome import LeaseOutcome
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.janitor.settings import RetentionSettings
    from app.services.redis.connection_provider import RedisClient

DEFAULT_INTERVAL_SECONDS = 60.0
DEFAULT_ALERT_LENGTH = 500_000
LEADER_KEY = "redis_streams:retention:leader"
_WARN_EVERY_SECONDS = 600.0
# A group that has read, or whose stream nobody has read, is reported as having no consumers only once passes have found
# it empty for this long. A consumer makes its groups before it reads them and deletes itself when it stops, and a
# replica removes one that sat idle; a start, a rolling update or a consumer that reads again puts one back within
# seconds, so one empty pass says nothing about the group.
EMPTY_GROUP_GRACE_SECONDS = DEFAULT_INTERVAL_SECONDS
# One ``XTRIM ~`` removes at most its LIMIT, and a pass used to make one call per stream, so a stream acked faster than
# LIMIT per interval grew without bound. A pass now repeats a stream's trim while it keeps hitting the cap.
TRIM_LIMIT = 10_000
MAX_TRIM_LIMIT = 100_000
# A call that removes nothing is repeated with a larger LIMIT, up to MAX_TRIM_LIMIT, because Redis never removes a radix
# node larger than the LIMIT and a stream whose head node is never removed grows without bound. Removing a node is
# intrinsic work: it cannot be done in parts (one node is at most 1 GB: a 1 GB node takes about 60 ms to free on 7.2). A
# grown call also removes the nodes behind the head, up to three times the head node's entries, before any byte check:
# with entries up to 20 KB behind it that is at most about 16 ms; with 64 KB entries 24 ms, 100 KB 36 ms, and 1 MB entries
# 110 ms on Redis 7.2 (6.2: under 9 ms), which is outside the 20 KB range the 50 ms gate covers.
# Wall-clock time the repeats of one pass may take, counted from the end of the first round (which is never cut).
TRIM_BUDGET_SECONDS = 10.0
# After a pass that ended on its budget with backlog left, the next pass starts after this instead of the interval.
CATCH_UP_DELAY_SECONDS = 1.0
# Trim scripts run one after another inside Redis, and every other client waits meanwhile. How long a script runs
# follows the bytes it frees (10,000 entries of 20 KB, 200 MB: about 25 ms), which the stream does not say: a size
# taken from a few entries is wrong for a stream of mixed sizes. So the bound is measured inside the script, which
# holds whatever the entries are: a script trims in chunks of a few nodes, reads the memory Redis really freed after each
# (INFO memory: about 10 us; TIME cannot be used, a script sees one frozen time) and stops, with its work not done,
# once it has freed its share (the next round carries on). The scripts of one round trip share
# ``TRIM_TRIP_BUDGET_BYTES``, so a trip holds Redis for about 12 ms plus the last chunk of each script. Streams share a
# trip up to ``MAX_SCRIPTS_PER_TRIP`` (a trip costs a loop turn or more on a busy process: the 22 retained streams are
# one trip).
TRIM_TRIP_BUDGET_BYTES = 96 * 1024 * 1024
MAX_SCRIPTS_PER_TRIP = 24
# Entries per XTRIM call inside a script, at least: the budget check comes between calls, so this is what one call
# of 20 KB entries holds Redis for (200 x 20 KB: about 0.5 ms). Never below twice the average radix node (Redis
# removes no node larger than the LIMIT).
MIN_TRIM_CHUNK = 200

# Decide and trim in one step. Reading the groups and then trimming from a snapshot lets a group created, or a consumer
# that joins, in between lose its first entries while they are pending; a script runs atomically, so nothing can act
# between its reads and its XTRIM. The decision is the one ``StreamRetention._classify`` documents: a stream no group
# reads (no group, or every group has no consumer and has read nothing) is capped by length; any other is trimmed to
# the lowest point a group still needs (its oldest pending entry, else its last-delivered id).
# ARGV: mode ("main": decide and trim; "age": only a capped-by-length stream, ``MINID ~ age`` ; "exact": the same,
# ``MINID = age``), LIMIT (0: none), MAXLEN, "1" if MINID may be used, the age id, CHUNK (entries per XTRIM call),
# BUDGET (bytes this script may free before it stops between two calls), GROW_TO (the largest LIMIT a call that removed
# nothing is repeated with). Returns {kind, removed, more}: ``more`` is 1
# when it stopped (LIMIT reached or budget spent) while its last call was still removing a lot.
_TRIM_SCRIPT = """
local function parts(id)
  local ms, seq = string.match(id, '^(%d+)-(%d+)$')
  return tonumber(ms), tonumber(seq)
end
local function before(a, b)
  local am, as = parts(a)
  local bm, bs = parts(b)
  if am ~= bm then return am < bm end
  return as < bs
end
if redis.replicate_commands then redis.replicate_commands() end  -- 6.2 with verbatim script replication refuses a write after XINFO; gone from 8
local mode, limit, maxlen, minid_ok, age_id = ARGV[1], ARGV[2], ARGV[3], ARGV[4], ARGV[5]
local chunk, budget, grow_to = tonumber(ARGV[6]), tonumber(ARGV[7]), tonumber(ARGV[8])
local function used()
  local ok, info = pcall(redis.call, 'INFO', 'memory')
  return ok and tonumber(string.match(info, 'used_memory:(%d+)')) or nil
end
local groups = redis.call('XINFO', 'GROUPS', KEYS[1])
local unread, lowest = true, nil
for _, g in ipairs(groups) do
  local f = {}
  for i = 1, #g, 2 do f[g[i]] = g[i + 1] end
  local floor = f['last-delivered-id'] or '0-0'
  local s = redis.call('XPENDING', KEYS[1], f['name'])
  if s[1] > 0 then
    if not s[2] then error('XPENDING reports pending entries but no oldest one') end
    if before(s[2], floor) then floor = s[2] end
  end
  if f['consumers'] ~= 0 or floor ~= '0-0' then unread = false end
  if lowest == nil or before(floor, lowest) then lowest = floor end
end
local kind = 'none'
if unread then
  kind = 'maxlen'
elseif minid_ok == '1' and lowest ~= nil and lowest ~= '0-0' then
  kind = 'minid'
end
local removed, more = 0, 0
local limited = tonumber(limit) > 0
-- XTRIM ~ in chunks while the last call still removed a lot, until LIMIT entries or the byte budget is spent. Memory
-- that cannot be read counts as 16 KB an entry (stops early, never late). Redis never removes a radix node larger than
-- the LIMIT of the call, and a stream can hold nodes of very different sizes (stream-node-max-entries above the chunk,
-- tiny entries first): a call that removes nothing is repeated with a LIMIT four times as large, up to GROW_TO (not the
-- LIMIT of the script: a head node may hold more entries than that), so the largest node fits; the next chunk is a
-- normal one again. What a call frees is measured after it, so a grown call can overshoot (see MAX_TRIM_LIMIT).
local function trim(by, threshold)
  if not limited then return redis.call('XTRIM', KEYS[1], by, '~', threshold) end
  local cap = tonumber(limit)
  local base = math.max(1, math.min(chunk, cap))
  local total, freed = 0, 0
  local before = used()
  while true do
    local step = base
    local n = redis.call('XTRIM', KEYS[1], by, '~', threshold, 'LIMIT', step)
    local grew = false
    while n == 0 and step < grow_to do
      step = math.min(step * 4, grow_to)
      n = redis.call('XTRIM', KEYS[1], by, '~', threshold, 'LIMIT', step)
      grew = n > 0
    end
    local after = used()
    total = total + n
    freed = freed + (before and after and math.max(0, before - after) or n * 16384)
    before = after
    if n == 0 or (n * 2 < step and not grew) then break end
    if total + step > cap or freed >= budget then more = 1 break end
  end
  return total
end
if mode == 'main' then
  if kind == 'maxlen' then removed = trim('MAXLEN', maxlen)
  elseif kind == 'minid' then removed = trim('MINID', lowest) end
elseif kind ~= 'maxlen' or minid_ok ~= '1' then
  kind = 'none'
elseif mode == 'age' then
  removed = trim('MINID', age_id)
else
  removed = redis.call('XTRIM', KEYS[1], 'MINID', '=', age_id)
end
return {kind, removed, more}
"""
# Streams the Node services produce that have no entry in the Python ``Topic`` enum.
_NODE_ONLY_TOPICS = ("token-events", "mail-events", "conversation-changes")
# Capped on write by its producer and never consumed.
_UNTRIMMED_TOPICS = ("health-check",)


def retained_streams() -> list[str]:
    """Every stream a service produces and a group may consume, lanes included.

    Derived from the topic, stage and lane configuration, never SCAN, so a topic added
    to ``Topic`` or a stage added to the indexing pipeline is covered; a Node-only topic
    must be added to ``_NODE_ONLY_TOPICS`` (a test cross-checks the Node ``BrokerTopic``
    enum), and the edition's own streams come from ``extra_retained_streams`` and
    ``extra_pipeline_stages``.
    """
    from app.edition_services import extra_pipeline_stages, extra_retained_streams
    from app.modules.pipeline.registry import PIPELINE_TOPIC_PREFIX, stage_topics
    from app.services.messaging.messaging_factory import lane_topics_for

    topics = (
        [t.value for t in Topic if t.value not in _UNTRIMMED_TOPICS]
        + stage_topics()
        + [f"{PIPELINE_TOPIC_PREFIX}{spec.stage.name}" for spec in extra_pipeline_stages()]
        + list(_NODE_ONLY_TOPICS)
        + list(extra_retained_streams())
    )
    return [stream for topic in topics for stream in lane_topics_for(topic, MessageBrokerType.REDIS)]


def external_streams(settings: RetentionSettings | None = None) -> dict[str, int]:
    """Retained streams whose groups belong to a reader outside PipesHub, with the longest an entry may stay (ms)
    while no group reads it, from ``settings`` (the stored ``dataRetention``) or else the env and defaults. Their groups
    are never removed by the janitor."""
    from app.edition_services import external_stream_max_age_ms

    return dict(external_stream_max_age_ms(settings))


class ExternalStreamAges:
    """``external_streams`` from the stored ``dataRetention``, read again on every call. A failed read keeps the last
    limits read (none before the first), so an unreadable setting never trims sooner than the stored window says."""

    def __init__(self, settings_config: Callable[[], Awaitable[ConfigurationService]]) -> None:
        self._settings_config = settings_config
        self._last: dict[str, int] = {}

    async def __call__(self) -> dict[str, int]:
        from app.services.janitor.settings import load_retention_settings

        try:
            self._last = external_streams(await load_retention_settings(await self._settings_config()))
        except Exception as e:
            logging.getLogger(__name__).debug("Stream age limits unchanged: settings unreadable: %s", error_text(e))
        return self._last


class _Lease(Protocol):
    async def try_acquire(self) -> bool: ...

    # Optional: ``async def acquire(self) -> LeaseOutcome``, for a lease that can say it is unavailable only
    # because Redis is full (see ``trim_once``). Any other answer from it means "do not trim".


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _field(mapping: dict, name: str) -> object:
    return mapping.get(name, mapping.get(name.encode()))


def _id_key(entry_id: str) -> tuple[int, int]:
    ms, _, seq = entry_id.partition("-")
    return int(ms), int(seq or 0)


@dataclass
class _Plan:
    """What one stream needs right now, from one read of its groups and their pending entries."""

    groups: list[dict]
    floors: dict[str, str]
    kind: str  # "maxlen" (no group reads it), "minid" (trim behind the groups) or "none"
    floor: str | None


@dataclass
class _Work:
    stream: str
    plan: _Plan
    limit: int
    age_ms: int | None
    phase: str = "main"  # main -> age -> exact -> done
    done: bool = False
    capped: bool = False  # the last call stopped with work left (or removed half its LIMIT): there may be more
    age_id: str = ""
    chunk: int = MIN_TRIM_CHUNK  # entries per XTRIM call inside the script
    info: dict = field(default_factory=dict)


class StreamRetention:
    def __init__(
        self,
        redis: "RedisClient",
        logger: "Logger",
        lease: _Lease,
        alert_length: int = DEFAULT_ALERT_LENGTH,
        no_group_maxlen: int = DEFAULT_ALERT_LENGTH,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._redis = redis
        self._logger = logger
        self._lease = lease
        self._alert_length = alert_length
        self._no_group_maxlen = no_group_maxlen
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._behind = False
        self._limit_unsupported = False
        self._minid_unsupported = False
        self._last_warned: dict[str, float] = {}
        # (stream, group) -> when a pass first found the group without consumers, for the groups the last audit
        # found so. Dropped at the start of every pass and rebuilt by its audit (see ``trim_once``).
        self._empty_since: dict[tuple[str, str], float] = {}

    def _warn(self, key: str, message: str, *args: object, level: int = logging.WARNING) -> None:
        """Log at most once per ``_WARN_EVERY_SECONDS`` per key: a pass runs every minute."""
        now = time.monotonic()
        if now - self._last_warned.get(key, -_WARN_EVERY_SECONDS) >= _WARN_EVERY_SECONDS:
            self._last_warned[key] = now
            self._logger.log(level, message, *args)

    def report_failure(self, error: Exception) -> None:
        self._warn("pass-failed", "Stream retention pass failed: %s: %s", type(error).__name__, error, level=logging.ERROR)

    async def _outcome(self) -> LeaseOutcome:
        acquire = getattr(self._lease, "acquire", None)
        if acquire is None:
            return LeaseOutcome.HELD if await self._lease.try_acquire() else LeaseOutcome.NOT_HELD
        outcome = await acquire()
        if outcome is LeaseOutcome.MEMORY_CAPPED:
            self._warn(
                "memory-capped",
                "Redis is at its memory limit and the retention lease cannot be taken; "
                "trimming streams without it until memory is freed",
            )
        return outcome

    async def _group_floors(self, stream: str, groups: list[dict]) -> dict[str, str]:
        # Order matters: ``groups`` (last-delivered-id) was read before the pending summary read here. An entry
        # delivered between the two reads is above the floor; reading pending first would put it below it.
        floors: dict[str, str] = {}
        for group in groups:
            name = _text(_field(group, "name"))
            floor = _text(_field(group, "last-delivered-id") or "0-0")
            summary = await self._redis.xpending(stream, name)  # type: ignore[union-attr]
            head = _field(summary, "min")
            if int(_field(summary, "pending") or 0) and head:
                floor = min(floor, _text(head), key=_id_key)
            floors[name] = floor
        return floors

    async def safe_id(self, stream: str, groups: list[dict] | None = None) -> str | None:
        """The id below which no consumer group needs entries, or None to keep all."""
        if groups is None:
            groups = await self._redis.xinfo_groups(stream)  # type: ignore[union-attr]
        return self._lowest(await self._group_floors(stream, groups))

    @staticmethod
    def _unread(group: dict, floors: dict[str, str]) -> bool:
        """No consumer has joined and nothing was delivered: the group holds nothing back yet."""
        return int(_field(group, "consumers") or 0) == 0 and floors[_text(_field(group, "name"))] == "0-0"

    @staticmethod
    def _lowest(floors: dict[str, str]) -> str | None:
        """The lowest floor of any group: nothing at or above it may be trimmed."""
        return min(floors.values(), key=_id_key) if floors else None

    @property
    def behind(self) -> bool:
        """True when the last pass stopped on its time budget with entries left to trim."""
        return self._behind

    async def _batch(self, calls: "list[tuple[str, tuple, dict]]") -> list:
        """Run commands in one round trip (a pipeline, no transaction); an error is returned in its slot, never raised.
        A client without pipelines is called one command at a time."""
        if not calls:
            return []
        pipeline = getattr(self._redis, "pipeline", None)
        if pipeline is None:
            out: list = []
            for method, args, kwargs in calls:
                try:
                    out.append(await getattr(self._redis, method)(*args, **kwargs))
                except Exception as e:
                    out.append(e)
            return out
        pipe = pipeline(transaction=False)
        for method, args, kwargs in calls:
            getattr(pipe, method)(*args, **kwargs)
        return list(await pipe.execute(raise_on_error=False))

    def _classify(self, groups: list[dict], floors: dict[str, str]) -> _Plan:
        floor = self._lowest(floors)
        if not floors or all(self._unread(g, floors) for g in groups):
            return _Plan(groups, floors, "maxlen", floor)
        if not self._minid_unsupported and floor and floor != "0-0":
            return _Plan(groups, floors, "minid", floor)
        return _Plan(groups, floors, "none", floor)

    @staticmethod
    def _floors_of(groups: list[dict], summaries: list) -> dict[str, str]:
        """Same rule as ``_group_floors``, from summaries already read (which must have been read after ``groups``)."""
        floors: dict[str, str] = {}
        for group, summary in zip(groups, summaries, strict=True):
            floor = _text(_field(group, "last-delivered-id") or "0-0")
            head = _field(summary, "min")
            if int(_field(summary, "pending") or 0) and head:
                floor = min(floor, _text(head), key=_id_key)
            floors[_text(_field(group, "name"))] = floor
        return floors

    def _chunk_for(self, info: dict, limit: int) -> int:
        """Entries per XTRIM call inside a script: a few nodes, so the script can stop on its time budget between calls."""
        try:
            length = int(_field(info, "length") or 0)
            nodes = int(_field(info, "radix-tree-keys") or 0)
        except (TypeError, ValueError):
            return limit
        if not nodes:
            return limit
        return min(limit, max(MIN_TRIM_CHUNK, 2 * (length // nodes)))

    def _limit_for(self, info: dict) -> int:
        """LIMIT for one stream: Redis never removes a radix node larger than it, so it exceeds the average node."""
        try:
            length = int(_field(info, "length") or 0)
            nodes = int(_field(info, "radix-tree-keys") or 0)
        except (TypeError, ValueError):
            return TRIM_LIMIT
        per_node = length // nodes if nodes else 0
        return min(MAX_TRIM_LIMIT, max(TRIM_LIMIT, 2 * per_node))

    def _script_args(self, work: _Work, *, with_limit: bool = True, budget_bytes: int = 0) -> tuple:
        mode = work.phase
        limit = work.limit if mode != "exact" and with_limit and not self._limit_unsupported else 0
        return (
            _TRIM_SCRIPT, 1, work.stream, mode, limit, self._no_group_maxlen, "0" if self._minid_unsupported else "1",
            work.age_id, work.chunk, budget_bytes, MAX_TRIM_LIMIT,
        )

    async def _trim_call(self, work: _Work, prior: object) -> tuple[str, int, bool]:
        """The answer of one trim script run (``prior``: its pipelined answer, ``[kind, removed, more]`` or the error)."""
        sent_limit = work.phase != "exact" and not self._limit_unsupported
        try:
            if isinstance(prior, Exception):
                raise prior
            kind, removed, *rest = prior  # type: ignore[misc]
            return _text(kind), int(removed), bool(rest and int(rest[0]))
        except ResponseError as e:
            # Only the parser rejecting an argument (Redis < 6.2) is permanent. READONLY (failover), LOADING,
            # WRONGTYPE etc. are retried by the next pass.
            if "syntax error" not in str(e).lower():
                raise
            if sent_limit:
                try:
                    kind, removed, *_ = await self._redis.execute_command("EVAL", *self._script_args(work, with_limit=False))  # type: ignore[union-attr]
                except ResponseError as e2:
                    if "syntax error" not in str(e2).lower():
                        raise
                    e = e2
                else:
                    if not self._limit_unsupported:
                        self._logger.error(
                            "XTRIM ... LIMIT failed (%s). Trimming goes on one call per stream and pass, "
                            "which keeps up with about %d entries per interval only.", error_text(e), TRIM_LIMIT,
                        )
                    self._limit_unsupported = True
                    return _text(kind), int(removed), False
            self._minid_unsupported = True
            self._logger.error(
                "XTRIM MINID failed (%s). Redis 6.2 or newer is required to trim streams behind "
                "consumers; trimming is disabled until restart and streams will grow without bound.",
                error_text(e),
            )
            return "minid", 0, False

    def _call_for(self, work: _Work) -> bool:
        """Whether this stream needs a trim script run now (False: it is done); sets the age id of an age trim. Round one's reads only
        decide to skip: a stream no group needs anything from yet is left alone this pass (trimming less is safe); what
        to trim is decided inside the script, atomically with the trim."""
        if work.phase == "main":
            if work.plan.kind == "none":
                return False
            work.age_id = ""
        else:
            if work.age_ms is None or self._minid_unsupported:
                return False
            work.age_id = f"{max(0, int(self._clock() * 1000) - work.age_ms)}-0"
        return True

    @staticmethod
    def _trips(works: "list[_Work]") -> "list[list[_Work]]":
        """Split the streams to trim into round trips of at most ``MAX_SCRIPTS_PER_TRIP`` scripts."""
        return [works[i:i + MAX_SCRIPTS_PER_TRIP] for i in range(0, len(works), MAX_SCRIPTS_PER_TRIP)]

    async def _round(self, works: list[_Work], trimmed: dict[str, int]) -> None:
        """One trim script run for each of these streams, ``MAX_SCRIPTS_PER_TRIP`` to a round trip, the scripts of a trip
        sharing ``TRIM_TRIP_BUDGET_BYTES`` between them."""
        ready: list[_Work] = []
        for work in works:
            if self._call_for(work):
                ready.append(work)
            else:
                work.done = True
        results: list = []
        for trip in self._trips(ready):
            budget = TRIM_TRIP_BUDGET_BYTES // len(trip)
            results += await self._batch([("execute_command", ("EVAL", *self._script_args(w, budget_bytes=budget)), {}) for w in trip])
        for work, result in zip(ready, results, strict=True):
            try:
                kind, removed, more = await self._trim_call(work, result)
            except Exception as e:
                self._skip(work.stream, e)
                work.done = True
                continue
            self._advance(work, trimmed, kind, removed, more=more)

    def _advance(self, work: _Work, trimmed: dict[str, int], kind: str, removed: int, *, more: bool = False) -> None:
        if kind == "none":
            work.done, work.capped = True, False
            return
        trimmed[work.stream] = trimmed.get(work.stream, 0) + removed
        work.capped = work.phase != "exact" and (more or removed >= work.limit // 2) and not self._limit_unsupported
        if work.phase == "main" and removed == 0 and not work.capped and not trimmed[work.stream]:
            self._warn_stuck(work, kind)
        if work.capped:
            return
        if work.phase == "main":
            ageing = kind == "maxlen" and work.age_ms is not None and not self._minid_unsupported
            work.phase = "age" if ageing else "done"
        elif work.phase == "age":
            work.phase = "exact"
        else:
            work.phase = "done"
        work.done = work.phase == "done"

    def _warn_stuck(self, work: _Work, kind: str) -> None:
        """A call removed nothing although a whole LIMIT of entries is past the trim point: nodes larger than the limit, or (MINID) an
        entry not acknowledged yet in the first node."""
        info = work.info
        try:
            length = int(_field(info, "length") or 0)
            first = _field(info, "first-entry")
            first_id = _text(first[0]) if first else None
            nodes = int(_field(info, "radix-tree-keys") or 0)
        except (TypeError, ValueError, IndexError):
            return
        plan = work.plan
        average = length // nodes if nodes else 0
        behind = (
            length - self._no_group_maxlen >= work.limit if kind == "maxlen"
            else bool(first_id and plan.floor and _id_key(first_id) < _id_key(plan.floor) and length >= work.limit)
        )
        if behind:
            # A MINID trim also removes nothing while its first node still holds an entry a group has not acknowledged
            # (that ends when the entry is acknowledged); node settings do not help then, so the line names both causes.
            pinned = (
                "; or its first node still holds an entry a consumer group has not acknowledged, which ends when that "
                "entry is acknowledged" if kind == "minid" else ""
            )
            self._warn(
                f"stuck:{work.stream}",
                "XTRIM removed nothing from %s (%d entries) although entries are past the trim point: its radix nodes "
                "(%d entries on average) include one larger than the call limit of %d entries "
                "(stream-node-max-entries / stream-node-max-bytes), and it will keep growing%s",
                work.stream, length, average, work.limit, pinned,
            )

    async def _round_one(self, streams: list[str], max_age_ms: "Mapping[str, int] | None") -> list[_Work]:
        """The reads for every stream in two round trips: groups and stream info, then pending summaries, in that
        order for each stream (``_group_floors`` explains why)."""
        works: list[_Work] = []
        reads = await self._batch(
            [c for s in streams for c in (("xinfo_groups", (s,), {}), ("xinfo_stream", (s,), {}))]
        )
        pending_calls: list = []
        staged: list[tuple[str, list[dict], dict]] = []
        for i, stream in enumerate(streams):
            groups, info = reads[2 * i], reads[2 * i + 1]
            err = groups if isinstance(groups, Exception) else info if isinstance(info, Exception) else None
            if err is not None:
                self._skip(stream, err)
                continue
            staged.append((stream, groups, info))
            pending_calls += [("xpending", (stream, _text(_field(g, "name"))), {}) for g in groups]
        pendings = await self._batch(pending_calls)
        cursor = 0
        for stream, groups, info in staged:
            summaries = pendings[cursor:cursor + len(groups)]
            cursor += len(groups)
            bad = next((x for x in summaries if isinstance(x, Exception)), None)
            if bad is not None:
                self._skip(stream, bad)
                continue
            plan = self._classify(groups, self._floors_of(groups, summaries))
            work = _Work(stream, plan, self._limit_for(info), (max_age_ms or {}).get(stream), info=info)
            work.chunk = self._chunk_for(info, work.limit)
            works.append(work)
        return works

    def _skip(self, stream: str, error: object) -> None:
        # One stream's error (missing, failover, wrong type) must not stop the others.
        if "no such key" in str(error).lower():
            self._logger.debug("Stream %s does not exist yet", stream)
        else:
            self._warn(f"skip:{stream}", "Stream retention skipped %s: %s: %s", stream, type(error).__name__, error)

    async def trim_once(self, streams: "Iterable[str]", max_age_ms: "Mapping[str, int] | None" = None) -> dict[str, int]:
        """One pass; returns entries trimmed per stream. A no-op unless this replica leads or Redis is full.

        ``max_age_ms``: per stream, the longest an entry stays while no group reads the stream.

        Round one is whole: the reads of every stream (groups, stream info, pending summaries: for the audit warnings and the
        size of a call; they decide nothing), then one trim script run per stream, then the lengths. Each script is the whole
        decision and the trim in one atomic step (``_TRIM_SCRIPT``): it reads the groups and their pending entries, picks
        the trim point or the length cap, and trims, so a group created or a consumer that joins meanwhile cannot lose an
        entry. A stream that ended its trim on its own and has an age limit also gets its age trim in round one. Then the
        streams whose last call hit the cap are trimmed again, round-robin, until none is left or
        ``TRIM_BUDGET_SECONDS`` after round one is spent (``behind``).

        When Redis is full and never evicts, the lease cannot be created (``SET`` is refused) just when
        trimming is needed most. Trimming is safe from any replica, so that case trims without the lease: the
        trim point only moves forward, ``XTRIM`` removes only entries below it and is idempotent, and every
        command the pass uses is still allowed at the cap. The lease is taken again once memory is freed."""
        self._behind = False
        # Only the groups this pass finds empty are carried to the next one: a group that has a consumer again, or
        # whose stream could not be read, starts over. Taken before anything can fail or return, so a pass that does
        # not lead or that raises carries nothing.
        empty_before, self._empty_since = self._empty_since, {}
        if await self._outcome() not in (LeaseOutcome.HELD, LeaseOutcome.MEMORY_CAPPED):
            return {}
        trimmed: dict[str, int] = {}
        read_at = self._monotonic()  # when the groups are read: the audit runs after the trims, which may take long
        works = await self._round_one(list(streams), max_age_ms)
        await self._round(works, trimmed)
        # Round one is whole: a stream that ended its main trim on its own also gets its age trim (and the exact call
        # after a bounded ``~`` one) before the budget starts to count.
        while follow := [w for w in works if not w.done and not w.capped]:
            await self._round(follow, trimmed)
        deadline = self._monotonic() + TRIM_BUDGET_SECONDS
        while active := [w for w in works if not w.done]:
            if self._monotonic() >= deadline:
                self._behind = True
                break
            await self._sleep(0)
            await self._round(active, trimmed)
        lengths = await self._batch([("xlen", (w.stream,), {}) for w in works])
        for work, length in zip(works, lengths, strict=True):
            if isinstance(length, Exception):
                self._skip(work.stream, length)
                continue
            self._audit(work.stream, work.plan.groups, work.plan.floors, int(length), read_at, empty_before)
        return trimmed

    def _audit(
        self,
        stream: str,
        groups: list[dict],
        floors: dict[str, str],
        length: int,
        read_at: float,
        empty_before: "Mapping[tuple[str, str], float]",
    ) -> None:
        """Warnings about one stream, from the reads of this pass. ``read_at``: when this pass read the groups.
        ``empty_before``: when each group the pass before found without consumers was first found so."""
        over = length > self._alert_length
        if over:
            self._warn(
                f"len:{stream}",
                "Redis stream %s holds %d entries (alert at %d); consumers are behind "
                "and Redis memory is growing",
                stream, length, self._alert_length,
            )
        lowest = self._lowest(floors)
        capped = bool(groups) and all(self._unread(g, floors) for g in groups)
        for group in groups:
            name = _text(_field(group, "name"))
            if int(_field(group, "consumers") or 0) == 0:
                # The reads are one moment a minute. A consumer that stopped (it deletes itself) or was removed for
                # being idle leaves the group empty until one reads again, and a consumer that starts makes its groups
                # before it reads them, so the group is named only when the pass before found it empty too,
                # ``EMPTY_GROUP_GRACE_SECONDS`` or more ago. A group that never read beside one that did holds back
                # trimming from the first pass, so it is named at once.
                since = empty_before.get((stream, name), read_at)
                self._empty_since[(stream, name)] = since
                lasting = read_at - since >= EMPTY_GROUP_GRACE_SECONDS
                if capped:
                    if lasting:
                        self._warn(
                            f"unread:{stream}:{name}",
                            "Consumer group %s on stream %s has no consumers and has read nothing; "
                            "the stream is capped at %d entries until a consumer reads it",
                            name, stream, self._no_group_maxlen,
                        )
                elif lasting or self._unread(group, floors):
                    self._warn(
                        f"dead:{stream}:{name}",
                        "Consumer group %s on stream %s has no consumers; it holds back trimming "
                        "(delete it manually if it is abandoned)",
                        name, stream,
                    )
            elif over and floors[name] == lowest:
                self._warn(
                    f"slow:{stream}:{name}",
                    "Consumer group %s on stream %s is pinning trimming and is stalled or slow: "
                    "%s pending, lag %s",
                    name, stream, _field(group, "pending"), _field(group, "lag"),
                )


async def run_retention_loop(
    retention: StreamRetention,
    streams: "Iterable[str] | Callable[[], Iterable[str]]",
    interval: float = DEFAULT_INTERVAL_SECONDS,
    max_age_ms: "Mapping[str, int] | Callable[[], Awaitable[Mapping[str, int]]] | None" = None,
) -> None:
    """``max_age_ms`` may be a callable: it is awaited before every pass, so a changed setting applies without a restart.
    So may ``streams``, called (and awaited, if async) before every pass, for lanes added while the loop runs."""
    fixed = None if callable(streams) else list(streams)
    while True:
        try:
            if fixed is not None:
                current = fixed
            else:
                listed = streams()  # type: ignore[operator]
                current = list(await listed if inspect.isawaitable(listed) else listed)
            await retention.trim_once(current, await max_age_ms() if callable(max_age_ms) else max_age_ms)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            retention.report_failure(e)
        await asyncio.sleep(CATCH_UP_DELAY_SECONDS if getattr(retention, "behind", False) else interval)
