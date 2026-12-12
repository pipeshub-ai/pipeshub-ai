"""Redis-based retry tracking for message consumers.

Provides persistent retry count storage for Kafka and Redis Streams consumers.
Ensures retry counts survive restarts and are consistent across consumer instances.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional, override

from app.services.distributed.interface import (
    ATTEMPT_UNIT,
    IRetryTracker,
    attempt_charge,
)
from app.services.messaging.config import messaging_env
from app.services.messaging.redis_client import RedisClientRegistry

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


# Deletes ``ARGV[1]`` from the hash ``KEYS[1]`` only when its value ends with the attempt token ``ARGV[2]`` (after a ``:``, or is the
# whole value); an empty token deletes unconditionally. Returns 1 when it deleted, 0 when a newer attempt had replaced the entry.
_HDEL_IF_TOKEN_SCRIPT = """
local v = redis.call('HGET', KEYS[1], ARGV[1])
if not v then return 0 end
if ARGV[2] == '' or v == ARGV[2] or string.sub(v, -(#ARGV[2] + 1)) == ':' .. ARGV[2] then
  redis.call('HDEL', KEYS[1], ARGV[1])
  return 1
end
return 0
"""

# What a charge reads for a record whose process's running set is gone (expired or never written): the company is unknown, so the
# floor applies, not a whole attempt.
_COMPANY_LOST = 10 ** 6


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
    UNFINISHED_EPOCHS_KEY_PREFIX = "messaging:unfinished_e"
    # A per-record counter whose value orders the record's epoch entries (never the clock of whichever client wrote them).
    UNFINISHED_SEQ_KEY_PREFIX = "messaging:unfinished_n"
    EPOCH_RUNNING_KEY_PREFIX = "messaging:running"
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

    async def unfinished_score(self, work_key: str) -> int:
        """What *work_key*'s unfinished attempts are charged, by the company each found when its process died."""
        if self._redis is None and self._registry is None:
            raise RuntimeError("RetryManager not initialized. Call initialize() first.")
        count = await self.unfinished_attempts(work_key)
        return (await self._score(work_key, count))[0] if count > 0 else 0

    async def _score(self, work_key: str, count: int) -> tuple[int, list[str]]:
        """The charge of *count* unfinished attempts, and the epochs they name.

        Entries are ordered by the record's own sequence number. Each entry's charge is by the number of records its epoch was
        running (a running set that is gone: the floor). Attempts an image that does not record epochs started are counted as
        whole attempts and are taken to be the earliest, so every epoch after one is charged at the later floor.
        """
        entries = await self._client().hgetall(self._build_key(work_key, prefix=self.UNFINISHED_EPOCHS_KEY_PREFIX))
        started = sorted(((_text(epoch), _sequence(value)) for epoch, value in entries.items()), key=lambda e: e[1])
        started = started[max(0, len(started) - count):]  # a count that fell below the entries: the oldest are stale
        unmatched = max(0, count - len(started))
        total = unmatched * ATTEMPT_UNIT
        for index, (epoch, _) in enumerate(started):
            running = int(await self._client().hlen(self._build_key(epoch, prefix=self.EPOCH_RUNNING_KEY_PREFIX)))
            company = max(1, running) - 1 if running > 0 else _COMPANY_LOST
            total += attempt_charge(company, first=unmatched == 0 and index == 0)
        return total, [epoch for epoch, _ in started]

    @override
    async def start_charged_attempt(self, work_key: str, epoch: str, token: str = "") -> int:
        """Count the attempt as started by *epoch*; see ``IRetryTracker``."""
        unfinished = await self.start_attempt(work_key)
        epochs_key = self._build_key(work_key, prefix=self.UNFINISHED_EPOCHS_KEY_PREFIX)
        running_key = self._build_key(epoch, prefix=self.EPOCH_RUNNING_KEY_PREFIX)
        named: list[str] = []
        if unfinished <= 0:
            score_before = 0
            # Nothing is unfinished, so what an image that does not record epochs left when it settled the record is stale.
            await self._client().delete(epochs_key)
        else:
            score_before, named = await self._score(work_key, unfinished)
        sequence = await self._incr_with_ttl(self._build_key(work_key, prefix=self.UNFINISHED_SEQ_KEY_PREFIX))
        # The running set is written before the record's entry, so an entry never names a set that was not yet written.
        await self._client().hset(running_key, work_key, token or str(sequence))
        await self._client().expire(running_key, self.ttl_seconds)
        await self._client().hset(epochs_key, epoch, f"{sequence}:{token}" if token else str(sequence))
        await self._client().expire(epochs_key, self.ttl_seconds)
        # The hash just lived on, and an older epoch it names still needs the set that says who that process was running:
        # keep each such set at least as long as the entry that points at it.
        for earlier in named:
            await self._client().expire(self._build_key(earlier, prefix=self.EPOCH_RUNNING_KEY_PREFIX), self.ttl_seconds)
        return score_before

    @override
    async def finish_charged_attempt(self, work_key: str, *, settled: bool, epoch: str, token: str = "") -> None:
        """Count the attempt as finished; *epoch* is no longer running it. See ``IRetryTracker``.

        With a *token* the entries are taken back only while they are still this attempt's: a newer attempt of the same record in
        the same epoch (a delivery that started during this one's cleanup) has replaced them, and a finish that finds them
        replaced leaves them alone and settles nothing (the newer attempt's count must stand).
        """
        epochs_key = self._build_key(work_key, prefix=self.UNFINISHED_EPOCHS_KEY_PREFIX)
        running_key = self._build_key(epoch, prefix=self.EPOCH_RUNNING_KEY_PREFIX)
        current = True
        if token:
            current = bool(await self._client().eval(_HDEL_IF_TOKEN_SCRIPT, 1, epochs_key, epoch, token))
            await self._client().eval(_HDEL_IF_TOKEN_SCRIPT, 1, running_key, work_key, token)
        await self.finish_attempt(work_key, settled=settled and current)
        if not token:
            await self._client().hdel(running_key, work_key)
            if not settled:
                await self._client().hdel(epochs_key, epoch)
        if settled and current:
            await self._client().delete(epochs_key)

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
