"""Redis-based retry tracking for message consumers.

Provides persistent retry count storage for Kafka and Redis Streams consumers.
Ensures retry counts survive restarts and are consistent across consumer instances.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional, override

from redis.commands.core import AsyncScript

from app.services.distributed.interface import (
    ATTEMPT_UNIT,
    IRetryTracker,
    attempt_charge,
)
from app.services.messaging.config import messaging_env
from app.services.messaging.redis_client import RedisClientRegistry
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from logging import Logger

    from app.services.messaging.config import RedisConfig
    from app.services.redis.connection_provider import RedisClient as Redis


_INCR_WITH_TTL_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
return count
"""

_DECR_OR_DELETE_SCRIPT = """
local count = redis.call('DECR', KEYS[1])
if count <= 0 then redis.call('DEL', KEYS[1]) end
return count
"""


def _sequence(value: object) -> int:
    """The sequence number of a record's epoch entry (``<sequence>`` or ``<sequence>:<token>``)."""
    try:
        return int(_text(value).split(":", 1)[0])
    except ValueError:
        return 0


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


# One attempt's start, on the record's two keys (KEYS[1] the legacy count, KEYS[2] the epoch entries; the second is named so that both
# hash to one cluster slot). ARGV: epoch, token, ttl. Counts the attempt, gives it the record's next sequence number (a field of the
# entries hash, so there is no key of its own to leave behind), writes its entry and, for a token, the attempt's own sequence under '~<token>' (its
# registration: it survives the replacement of the entry by a newer attempt of the same epoch). Returns {count before, the entries before}.
_START_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[3])
local before = count - 1
local entries = {}
if before <= 0 then
  redis.call('DEL', KEYS[2])
else
  entries = redis.call('HGETALL', KEYS[2])
end
local sequence = redis.call('HINCRBY', KEYS[2], '_seq', 1)
local value = tostring(sequence)
if ARGV[2] ~= '' then value = value .. ':' .. ARGV[2] end
redis.call('HSET', KEYS[2], ARGV[1], value)
if ARGV[2] ~= '' then redis.call('HSET', KEYS[2], '~' .. ARGV[2], sequence .. '|' .. ARGV[1]) end
redis.call('EXPIRE', KEYS[2], ARGV[3])
return {before, entries}
"""

# One attempt's finish, on the same two keys. ARGV: epoch, token, settled (1 or 0), ttl. The token is compared, the entries taken back and the
# count updated in one step, so no other attempt's start can come between them and no failure can leave half of it done.
#   * A token with no registration ('~<token>' absent: its start never reached the script, or it was finished or settled over already) takes back
#     nothing at all, and the call returns 0.
#   * Not settled: the attempt's registration, its own entry (when no newer attempt of the same epoch has replaced it) and its count go.
#   * Settled (the record succeeded, so its crash history goes): every entry with a sequence number at or below the attempt's own (the one it
#     registered at its start, whatever has replaced its entry since) goes. An entry with a higher one belongs to an attempt that started
#     later (a newer attempt of the same epoch, or one in another process) and stays; the count becomes the number of entries kept, so a crash
#     of such an attempt is scored as a first attempt. With none kept, both keys go.
# Returns {1 when the entry was this attempt's else 0, a token of another attempt of the epoch that is still registered (or '')}.
_FINISH_SCRIPT = """
local registered = nil
if ARGV[2] ~= '' then
  registered = redis.call('HGET', KEYS[2], '~' .. ARGV[2])
  if not registered then return {0, ''} end
end
local stored = redis.call('HGET', KEYS[2], ARGV[1])
local current = 0
local own = 9007199254740991
if ARGV[2] ~= '' then
  own = tonumber(string.match(registered, '^(%d+)')) or 0
  redis.call('HDEL', KEYS[2], '~' .. ARGV[2])
  if stored and (stored == ARGV[2] or string.sub(stored, -(#ARGV[2] + 1)) == ':' .. ARGV[2]) then
    current = 1
    redis.call('HDEL', KEYS[2], ARGV[1])
  end
else
  current = 1
  if stored then
    own = tonumber(string.match(stored, '^(%d+)')) or 0
    redis.call('HDEL', KEYS[2], ARGV[1])
  end
end
if ARGV[3] == '1' then
  local all = redis.call('HGETALL', KEYS[2])
  local sequence = redis.call('HGET', KEYS[2], '_seq')
  local keep = {}
  local entries = 0
  local registrations = 0
  for i = 1, #all, 2 do
    if all[i] ~= '_seq' and (tonumber(string.match(all[i + 1], '^(%d+)')) or 0) > own then
      keep[#keep + 1] = all[i]
      keep[#keep + 1] = all[i + 1]
      if string.sub(all[i], 1, 1) == '~' then registrations = registrations + 1 else entries = entries + 1 end
    end
  end
  redis.call('DEL', KEYS[2])
  if entries == 0 and registrations == 0 then
    redis.call('DEL', KEYS[1])
  else
    if sequence then redis.call('HSET', KEYS[2], '_seq', sequence) end
    for i = 1, #keep, 2 do redis.call('HSET', KEYS[2], keep[i], keep[i + 1]) end
    redis.call('EXPIRE', KEYS[2], ARGV[4])
    -- one count for every attempt that is still registered (an attempt without a token has only its entry)
    redis.call('SET', KEYS[1], registrations > 0 and registrations or entries, 'EX', ARGV[4])
  end
else
  local count = redis.call('DECR', KEYS[1])
  if count <= 0 then redis.call('DEL', KEYS[1]) end
  if redis.call('HLEN', KEYS[2]) == 1 and redis.call('HEXISTS', KEYS[2], '_seq') == 1 then redis.call('DEL', KEYS[2]) end
end
-- a token of another attempt of this epoch still registered: the epoch's running set keeps naming this record while it runs
local survivor = ''
if ARGV[2] ~= '' then
  local rest = redis.call('HGETALL', KEYS[2])
  for i = 1, #rest, 2 do
    if string.sub(rest[i], 1, 1) == '~' and string.sub(rest[i + 1], -(#ARGV[1] + 1)) == '|' .. ARGV[1] then
      survivor = string.sub(rest[i], 2)
      break
    end
  end
end
return {current, survivor}
"""

# The record's count and its hash, read together (one step): a finish landing between two reads would leave the count high and the
# registration gone. KEYS: the count key and the entries hash. Returns {count, the hash's fields and values}.
_SNAPSHOT_SCRIPT = """
return {tonumber(redis.call('GET', KEYS[1]) or '0'), redis.call('HGETALL', KEYS[2])}
"""

# Takes ``ARGV[1]`` out of the hash ``KEYS[1]`` when its value is the attempt token ``ARGV[2]`` (or any value, for an empty token); with a
# surviving token ``ARGV[3]`` (another attempt of the same record in the epoch still runs) it names that one instead.
_HDEL_IF_TOKEN_SCRIPT = """
local v = redis.call('HGET', KEYS[1], ARGV[1])
if not v then return 0 end
if ARGV[2] == '' or v == ARGV[2] then
  local survivor = ARGV[3] or ''
  if survivor ~= '' then
    redis.call('HSET', KEYS[1], ARGV[1], survivor)
  else
    redis.call('HDEL', KEYS[1], ARGV[1])
  end
  return 1
end
return 0
"""

# What a charge reads for a record whose process's running set is gone or cannot be read: the company is unknown, so the floor
# applies, not a whole attempt.
_COMPANY_LOST = 10 ** 6
_SEQUENCE_FIELD = "_seq"


class RetryManager(IRetryTracker):
    """Redis-based retry tracking for message consumers.

    Stores retry counts in Redis with auto-expiring TTL to handle abandoned
    messages. Keys are explicitly deleted on successful processing or when
    max retries are reached (dead-lettering).

    Key format: messaging:retry:{message_id}
    Value: Integer retry count (1, 2, 3, ...)
    TTL: 24 hours (configurable)
    """

    KEY_PREFIX = "messaging:retry"
    DELIVERY_KEY_PREFIX = "messaging:deliveries"
    HANDBACK_KEY_PREFIX = "messaging:handbacks"
    # Per work key, not per message id, so not in _COUNTER_PREFIXES.
    UNFINISHED_KEY_PREFIX = "messaging:unfinished"
    # Which process (epoch) started each unfinished attempt, when (a hash per work key), and which work keys each epoch is
    # running (a set per epoch): the company a crash found a record in is the size of its epoch's set, read when the next
    # process meets the attempt. The count above stays what an image that does not weight reads.
    # (the record's entries live under a key named from its count key, see ``_entries_key``)
    # A new name: an earlier build kept this as a set under ``messaging:running``, and a key must not change type under one name.
    EPOCH_RUNNING_KEY_PREFIX = "messaging:running_h"
    _COUNTER_PREFIXES = (KEY_PREFIX, DELIVERY_KEY_PREFIX, HANDBACK_KEY_PREFIX)
    DEFAULT_TTL_SECONDS = 86400  # 24 hours

    def __init__(
        self,
        logger: Logger,
        redis_client: Optional[Redis] = None,
        redis_config: Optional[RedisConfig] = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        """Initialize RetryManager.

        Args:
            logger: Logger instance
            redis_client: Existing Redis client (preferred if available)
            redis_config: Redis configuration to create new client
            ttl_seconds: TTL for retry keys in seconds (default: 24 hours)

        Raises:
            ValueError: If neither redis_client nor redis_config is provided
        """
        self.logger = logger
        self._redis: Optional[Redis] = redis_client
        self._registry: Optional[RedisClientRegistry] = None
        self._scripts: dict[str, tuple[Any, AsyncScript]] = {}  # script source -> (the client it is registered on, the script)
        self._redis_config = redis_config
        self._owns_client = redis_client is None
        self.ttl_seconds = ttl_seconds
        # REDIS_KEY_NAMESPACE (R9): resolved once the provider is known
        # (`initialize()`); stays empty when a raw `redis_client` is
        # injected directly (mostly tests), same as an unset namespace.
        self._key_namespace = ""

        if redis_client is None and redis_config is None:
            raise ValueError("Either redis_client or redis_config must be provided")

    async def initialize(self) -> None:
        """Initialize Redis connection if not already provided."""
        if self._redis is not None or self._registry is not None:
            return

        if self._redis_config is None:
            raise ValueError("Redis config not available for initialization")

        # A registry rather than one client: retry counts are read and written
        # from the consumers' worker loop as well as the main loop, and a
        # redis.asyncio client binds to whichever loop first uses it. Handing
        # each loop its own removes the cross-thread hop those calls used to
        # need — the hop whose 5s deadline, when a busy loop overran it,
        # cancelled in-flight commands and forced their connections closed.
        self._registry = RedisClientRegistry(
            self.logger,
            self._redis_config,
            max_connections=messaging_env.concurrency_redis_max_connections,
            socket_timeout_seconds=messaging_env.concurrency_redis_timeout_seconds,
        )
        await self._registry.client().ping()
        self._key_namespace = self._registry.provider.key_namespace
        self.logger.info("RetryManager: Redis connection initialized")

    async def cleanup(self) -> None:
        """Close Redis connections if we own them."""
        if not self._owns_client:
            return
        if self._registry is not None:
            registry = self._registry
            self._registry = None
            self._key_namespace = ""
            await registry.aclose()
            self.logger.info("RetryManager: Redis connection closed")
        elif self._redis is not None:
            await self._redis.aclose()
            self._redis = None
            self.logger.info("RetryManager: Redis connection closed")

    def _client(self) -> Redis:
        """The client for the calling loop, or the explicitly injected one."""
        if self._redis is not None:
            return self._redis
        if self._registry is not None:
            return self._registry.client()
        raise RuntimeError("RetryManager is not initialized")

    def _keys_of(self, message_id: str) -> list[str]:
        """Every counter kept for *message_id*, the failure counter first."""
        return [self._build_key(message_id, prefix=prefix) for prefix in self._COUNTER_PREFIXES]

    def _build_key(self, message_id: str, prefix: str | None = None) -> str:
        """Build Redis key for a message.

        Args:
            message_id: Unique message identifier (e.g., "topic-partition-offset")

        Returns:
            Redis key in format: [{namespace}:]messaging:retry:{message_id}
        """
        namespace = f"{self._key_namespace}:" if self._key_namespace else ""
        return f"{namespace}{prefix or self.KEY_PREFIX}:{message_id}"

    async def increment_and_check(
        self, message_id: str, max_attempts: int
    ) -> tuple[int, bool]:
        """Increment retry count and check if max attempts reached.

        Atomically increments the retry count for a message and sets TTL.
        Returns the new count and whether the message should be dead-lettered.

        Args:
            message_id: Unique message identifier
            max_attempts: Maximum allowed delivery attempts

        Returns:
            Tuple of (current_count, should_dead_letter)
            - current_count: Number of delivery attempts (1-indexed)
            - should_dead_letter: True if count >= max_attempts

        Raises:
            RuntimeError: If Redis client is not initialized
        """
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")

        key = self._build_key(message_id)
        count = await self._incr_with_ttl(key)

        should_dead_letter = count >= max_attempts

        if should_dead_letter:
            self.logger.debug(
                "RetryManager: Message %s reached max attempts (%d/%d), will dead-letter",
                message_id,
                count,
                max_attempts,
            )
        else:
            self.logger.debug(
                "RetryManager: Message %s attempt %d/%d",
                message_id,
                count,
                max_attempts,
            )

        return count, should_dead_letter

    async def record_delivery(self, message_id: str) -> int:
        """Count one delivery of *message_id*; see ``IRetryTracker``."""
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        key = self._build_key(message_id, prefix=self.DELIVERY_KEY_PREFIX)
        return await self._incr_with_ttl(key)

    @override
    async def clear_deliveries(self, message_id: str) -> None:
        """Start *message_id*'s delivery count over; see ``IRetryTracker``."""
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        await self._client().delete(self._build_key(message_id, prefix=self.DELIVERY_KEY_PREFIX))

    async def record_handback(self, message_id: str) -> int:
        """Count one hand-back of *message_id*; see ``IRetryTracker``."""
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        return await self._incr_with_ttl(self._build_key(message_id, prefix=self.HANDBACK_KEY_PREFIX))

    async def get_handbacks(self, message_id: str) -> int:
        """Hand-backs counted for *message_id*; see ``IRetryTracker``."""
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        value = await self._client().get(self._build_key(message_id, prefix=self.HANDBACK_KEY_PREFIX))
        return int(value) if value else 0

    async def unfinished_attempts(self, work_key: str) -> int:
        """Attempts at *work_key* started and not finished; see ``IRetryTracker``."""
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        value = await self._client().get(self._build_key(work_key, prefix=self.UNFINISHED_KEY_PREFIX))
        return max(0, int(value)) if value else 0

    async def start_attempt(self, work_key: str) -> int:
        """Count an attempt at *work_key* as started; see ``IRetryTracker``."""
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        return await self._incr_with_ttl(self._build_key(work_key, prefix=self.UNFINISHED_KEY_PREFIX)) - 1

    async def finish_attempt(self, work_key: str, *, settled: bool) -> None:
        """Count an attempt at *work_key* as finished; see ``IRetryTracker``."""
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        key = self._build_key(work_key, prefix=self.UNFINISHED_KEY_PREFIX)
        if settled:
            await self._client().delete(key)
        else:
            await self._client().eval(_DECR_OR_DELETE_SCRIPT, 1, key)

    def _entries_key(self, work_key: str) -> str:
        """The record's epoch entries: a hash of epoch -> ``<sequence>[:<token>]`` (and the sequence counter), named with the count key as its
        hash tag so that both fall in one cluster slot and one script can update them together."""
        return "{" + self._build_key(work_key, prefix=self.UNFINISHED_KEY_PREFIX) + "}:e"

    async def _running(self, epoch: str) -> int:
        """How many records the epoch was running; 0 when the set is gone, and when it cannot be read (the floor is charged then)."""
        try:
            return int(await self._client().hlen(self._build_key(epoch, prefix=self.EPOCH_RUNNING_KEY_PREFIX)))
        except Exception as exc:  # the floor is charged, which counts the crash rather than dropping it
            log_failure(self.logger, "retry.running_set_unreadable", exc, level=logging.WARNING, note="charging a crash at its floor")
            return 0

    async def _charge(self, epochs: dict[str, tuple[int, int]], count: int) -> tuple[int, list[str]]:
        """The charge of *count* unfinished attempts, and the epochs they name.

        *epochs* maps each process that left attempts behind to ``(the record's sequence number of its latest attempt, how many
        attempts of it are unfinished)``. A process that died is one crash however many attempts of the record it was running (duplicates of
        one delivery), so it is charged once, by the number of records it was running; its other attempts are no further crash. Epochs are
        ordered by the record's own sequence number. A running set that is gone or unreadable charges the floor. Attempts an image that
        does not record epochs started are counted as whole attempts and are taken to be the earliest, so every epoch after one is charged
        at the later floor.
        """
        newest_first = sorted(epochs.items(), key=lambda e: e[1][0], reverse=True)
        remaining = count
        started: list[str] = []
        for epoch, (_, attempts) in newest_first:
            if remaining <= 0:  # a count that fell below the epochs': the oldest are stale
                break
            started.append(epoch)
            remaining -= attempts
        started.reverse()
        unmatched = max(0, remaining)
        total = unmatched * ATTEMPT_UNIT
        for index, epoch in enumerate(started):
            running = await self._running(epoch)
            company = max(1, running) - 1 if running > 0 else _COMPANY_LOST
            total += attempt_charge(company, first=unmatched == 0 and index == 0)
        return total, started

    @staticmethod
    def _parse(pairs: Any) -> tuple[dict[str, int], list[tuple[str, int]]]:  # noqa: ANN401
        """The record's hash as ``(epoch -> sequence of its entry, (epoch, sequence) of every registered attempt)``."""
        entries: dict[str, int] = {}
        registered: list[tuple[str, int]] = []
        for field, value in pairs:
            if field == _SEQUENCE_FIELD:
                continue
            if field.startswith("~"):
                sequence, _, epoch = _text(value).partition("|")
                registered.append((epoch, _sequence(sequence)))
            else:
                entries[field] = _sequence(value)
        return entries, registered

    @staticmethod
    def _crashed_epochs(
        entries: dict[str, int], registered: list[tuple[str, int]], count: int, epoch: str
    ) -> tuple[dict[str, tuple[int, int]], int]:
        """The processes that left unfinished attempts (``epoch -> (latest sequence, attempts)``) and the count of attempts they left.

        This process's own running attempts are taken out: they are not crashes (a process that crashed never starts again under its epoch),
        neither their entry nor their count. Every registered attempt of the epoch is taken out, not only the latest entry. A registration
        that names no epoch (an earlier build wrote none) belongs to no process: it stays in the count, as a whole attempt.
        """
        running = 0
        if epoch:
            running = max(sum(1 for e, _ in registered if e == epoch), 1 if epoch in entries else 0)
        latest: dict[str, int] = {name: sequence for name, sequence in entries.items() if name != epoch}
        registrations: dict[str, int] = {}
        for name, sequence in registered:
            if name and name != epoch:
                registrations[name] = registrations.get(name, 0) + 1
                latest[name] = max(latest.get(name, 0), sequence)
        # an epoch's attempts: its registrations, or its one entry when it has none (an attempt that registered no token)
        epochs = {name: (sequence, max(1, registrations.get(name, 0))) for name, sequence in latest.items()}
        return epochs, max(0, count - running)

    async def unfinished_score(self, work_key: str, epoch: str = "") -> int:
        """What *work_key*'s unfinished attempts are charged, by the company each found when its process died.

        With *epoch* (the calling process's), that process's own running attempts are left out, as ``start_charged_attempt`` leaves them out.
        """
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        count, flat = await self._script(_SNAPSHOT_SCRIPT)(
            keys=[self._build_key(work_key, prefix=self.UNFINISHED_KEY_PREFIX), self._entries_key(work_key)], args=[],
        )
        if int(count) <= 0:
            return 0
        count = int(count)
        entries, registered = self._parse((_text(flat[i]), flat[i + 1]) for i in range(0, len(flat), 2))
        epochs, crashed = self._crashed_epochs(entries, registered, count, epoch)
        return (await self._charge(epochs, crashed))[0] if crashed > 0 else 0

    def _script(self, source: str) -> AsyncScript:
        """The script registered once for the calling loop's client (redis-py's Script: EVALSHA, loading the script again after a NOSCRIPT)."""
        client = self._client()
        cached = self._scripts.get(source)
        if cached is None or cached[0] is not client:
            cached = (client, AsyncScript(client, source))
            self._scripts[source] = cached
        return cached[1]

    @override
    async def start_charged_attempt(self, work_key: str, epoch: str, token: str = "") -> int:
        """Count the attempt as started by *epoch*; see ``IRetryTracker``."""
        running_key = self._build_key(epoch, prefix=self.EPOCH_RUNNING_KEY_PREFIX)
        # The running set first: an entry then never names a set that was not yet written.
        await self._client().hset(running_key, work_key, token or "-")
        await self._client().expire(running_key, self.ttl_seconds)
        before, flat = await self._script(_START_SCRIPT)(
            keys=[self._build_key(work_key, prefix=self.UNFINISHED_KEY_PREFIX), self._entries_key(work_key)],
            args=[epoch, token, self.ttl_seconds],
        )
        entries, registered = self._parse((_text(flat[i]), flat[i + 1]) for i in range(0, len(flat), 2))
        epochs, crashed = self._crashed_epochs(entries, registered, int(before), epoch)
        score_before, named = await self._charge(epochs, crashed) if crashed > 0 else (0, [])
        # The hash just lived on, and an older epoch it names still needs the set that says who that process was running: keep each such set
        # at least as long as the entry that points at it. Housekeeping: a failure here costs only the older set's earlier expiry (the floor
        # is then charged), so it never fails the start.
        for earlier in named:
            try:
                await self._client().expire(self._build_key(earlier, prefix=self.EPOCH_RUNNING_KEY_PREFIX), self.ttl_seconds)
            except Exception as exc:
                log_failure(self.logger, "retry.running_set_ttl_refresh_failed", exc, level=logging.WARNING)
        return score_before

    @override
    async def finish_charged_attempt(self, work_key: str, *, settled: bool, epoch: str, token: str = "") -> None:
        """Count the attempt as finished; *epoch* is no longer running it. See ``IRetryTracker``.

        The count and the record's entries are updated by one script (``_FINISH_SCRIPT``). With a *token* the entry is taken back only while
        it is still this attempt's: a newer attempt of the same record in the same epoch (a delivery that started during this one's cleanup)
        has replaced it, and its entry and a count of one stand. A settled finish ends the record's crash history. The epoch's running set is
        released for this attempt only, by a second script (pointing at a surviving attempt of the epoch while one is registered, checked again
        afterwards and handed on to another registered attempt when that one has finished); a failure between the steps leaves a member that only
        expires.
        """
        _, survivor = await self._script(_FINISH_SCRIPT)(
            keys=[self._build_key(work_key, prefix=self.UNFINISHED_KEY_PREFIX), self._entries_key(work_key)],
            args=[epoch, token, 1 if settled else 0, self.ttl_seconds],
        )
        running_key = self._build_key(epoch, prefix=self.EPOCH_RUNNING_KEY_PREFIX)
        held, survivor = token or "", _text(survivor)
        # Hand the member on while it still names the attempt that held it. A survivor that finished between the steps (its own release found
        # the member naming another token and did nothing) is replaced by another attempt of the epoch that is still registered, or, with none
        # left, the member goes. Each pass needs the named survivor to have finished meanwhile, and stops once another writer changed the member.
        while await self._script(_HDEL_IF_TOKEN_SCRIPT)(keys=[running_key], args=[work_key, held, survivor]) and survivor:
            if await self._client().hexists(self._entries_key(work_key), "~" + survivor):
                return
            held, survivor = survivor, await self._registered_attempt(work_key, epoch)

    async def _registered_attempt(self, work_key: str, epoch: str) -> str:
        """A token of an attempt of *epoch* still registered for *work_key* (the same match as ``_FINISH_SCRIPT``'s survivor), or ''."""
        for field, value in (await self._client().hgetall(self._entries_key(work_key))).items():
            name = _text(field)
            if name.startswith("~") and _text(value).endswith("|" + epoch):
                return name[1:]
        return ""

    async def _incr_with_ttl(self, key: str) -> int:
        """INCR *key* and (re)set its TTL atomically; returns the new count.

        Issued separately, a Redis failure between the two left a counter with
        no TTL, persisting forever. A single-key Lua script rather than
        ``pipeline(transaction=True)``: RedisCluster refuses MULTI/EXEC
        outright ("transaction is deprecated in cluster mode") even for one
        slot, while EVAL is routed by KEYS[1] and behaves identically on
        standalone.
        """
        count = await self._client().eval(
            _INCR_WITH_TTL_SCRIPT, 1, key, self.ttl_seconds
        )
        return int(count)

    async def get_count(self, message_id: str) -> int:
        """Get current retry count for a message.

        Args:
            message_id: Unique message identifier

        Returns:
            Current retry count (0 if not found)

        Raises:
            RuntimeError: If Redis client is not initialized
        """
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")

        key = self._build_key(message_id)
        value = await self._client().get(key)
        return int(value) if value else 0

    async def clear(self, message_id: str) -> None:
        """Clear retry tracking for a message after successful processing.

        Should be called when:
        - Message processed successfully
        - Message dead-lettered (max retries reached)

        Args:
            message_id: Unique message identifier

        Raises:
            RuntimeError: If Redis client is not initialized
        """
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")

        # The delivery and hand-back counters go with the failure counter: a
        # record that completed (or was dead-lettered) must not carry them into
        # the next time its stable id is seen. Single-key DELs, not one
        # multi-key DEL, so each routes to its own slot on a cluster.
        async with self._client().pipeline(transaction=False) as pipe:
            for key in self._keys_of(message_id):
                pipe.delete(key)
            deleted, *_ = await pipe.execute()

        if deleted:
            self.logger.debug("RetryManager: Cleared retry tracking for %s", message_id)

    async def clear_batch(self, message_ids: list[str]) -> int:
        """Clear retry tracking for multiple messages.

        Args:
            message_ids: List of message identifiers to clear

        Returns:
            Number of keys deleted

        Raises:
            RuntimeError: If Redis client is not initialized
        """
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")

        if not message_ids:
            return 0

        # Pipelined per-key DELETE, not one multi-key DEL (R5): message ids
        # for the same batch routinely land in different Redis Cluster hash
        # slots, and a single `DEL k1 k2 ...` raises CROSSSLOT there.
        # redis-py's ClusterPipeline routes each command to its own node; on
        # standalone this is still one round trip.
        async with self._client().pipeline(transaction=False) as pipe:
            for msg_id in message_ids:
                for key in self._keys_of(msg_id):
                    pipe.delete(key)
            results = await pipe.execute()
        # Count cleared messages by their failure counter; the counters
        # alongside it are housekeeping.
        deleted = sum(1 for r in results[0::len(self._COUNTER_PREFIXES)] if r)

        self.logger.debug(
            "RetryManager: Cleared retry tracking for %d/%d messages",
            deleted,
            len(message_ids),
        )
        return deleted

    async def has_pending_retries(self, message_ids: list[str]) -> bool:
        """Check if any messages have pending retries.

        Args:
            message_ids: List of message identifiers to check

        Returns:
            True if any message has a retry count > 0

        Raises:
            RuntimeError: If Redis client is not initialized
        """
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")

        if not message_ids:
            return False

        # Pipelined per-key GET, not MGET (R5): redis-py's cluster `mget` is
        # atomic and raises CROSSSLOT across slots (unlike `delete`, which it
        # happens to split per slot); `mget_nonatomic` would dodge that but
        # a pipeline gets the same one-round-trip behaviour uniformly across
        # both cluster and standalone.
        keys = [self._build_key(msg_id) for msg_id in message_ids]
        async with self._client().pipeline(transaction=False) as pipe:
            for key in keys:
                pipe.get(key)
            values = await pipe.execute()

        return any(v is not None and int(v) > 0 for v in values)
