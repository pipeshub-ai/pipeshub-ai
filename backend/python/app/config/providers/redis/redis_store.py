import asyncio
import json
import random
import re
import threading
import uuid
from collections.abc import Collection
from typing import TYPE_CHECKING, Callable, Generic, List, Optional, TypeVar

from app.config.key_value_store import (
    KeyValueStore,
    RawBytes,
    StoredValueUnreadable,
    WriteGuard,
)
from app.core.org_context import spawn_detached
from app.services.redis.config import ClientOptions, RedisConnectionConfig
from app.services.redis.connection_provider_factory import get_redis_provider
from app.utils.error_class import error_text
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from app.services.redis.connection_provider import (
        IRedisConnectionProvider,
        RedisClient,
    )

logger = create_logger("redis_store")

T = TypeVar("T")

# Characters SCAN MATCH reads as a glob.
_GLOB_SPECIAL = re.compile(r"([\\*?\[\]])")

# Keys SCAN examines per round trip. SCAN walks the whole database whatever MATCH is, and
# Redis' default of 10 made every directory listing one round trip per 10 keys in it, which
# took seconds on a shared Redis. Each round trip also waits for a turn of the event loop: with
# 377,000 keys and turns of 5 ms, 1,000 a trip took 6 s and 5,000 took 1.3 s. One call of 5,000
# holds Redis for 1 to 3 ms; much more would keep its other clients waiting.
_SCAN_COUNT = 5000
_CLOSE_ELSEWHERE_TIMEOUT_S = 5.0  # for a client that another thread's event loop has to close

# Compare-and-set in one round trip. ARGV[3] = "1" means "only if the key is absent". KEEPTTL: a swap
# must not make an expiring key permanent. With a guard (KEYS[2], its bytes in ARGV[4]) the write also needs the
# guard key to hold exactly those bytes, in the same script: answers 2 when it does not.
_CAS_SCRIPT = """
if #KEYS > 1 then
  local g = redis.call('GET', KEYS[2])
  if (not g) or g ~= ARGV[4] then return 2 end
end
local cur = redis.call('GET', KEYS[1])
if ARGV[3] == '1' then
  if cur then return 0 end
elseif (not cur) or cur ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[2], 'KEEPTTL')
return 1
"""

_CAS_DELETE_SCRIPT = """
if #KEYS > 1 then
  local g = redis.call('GET', KEYS[2])
  if (not g) or g ~= ARGV[2] then return 2 end
end
local cur = redis.call('GET', KEYS[1])
if (not cur) or cur ~= ARGV[1] then
  return 0
end
redis.call('DEL', KEYS[1])
return 1
"""

# Retry configuration
RETRY_BASE_DELAY = 0.5  # seconds
RETRY_MAX_DELAY = 30.0  # seconds
CLEAR_ALL = "__CLEAR_ALL__"


class RedisDistributedKeyValueStore(KeyValueStore[T], Generic[T]):
    """
    Redis-based implementation of the distributed key-value store.

    This implementation provides a persistent key-value store using Redis
    as the backend, with support for TTL and prefix-based key operations.

    Attributes:
        client: Redis async client
        serializer: Function to convert values to bytes
        deserializer: Function to convert bytes back to values
        key_prefix: Prefix for all keys stored in Redis
    """

    def __init__(
        self,
        serializer: Callable[[T], bytes],
        deserializer: Callable[[bytes], T],
        host: str,
        port: int,
        password: Optional[str] = None,
        db: int = 0,
        key_prefix: str = "pipeshub:kv:",
        connect_timeout: float = 10.0,
    ) -> None:
        """
        Initialize the Redis store.

        Args:
            serializer: Function to convert values to bytes
            deserializer: Function to convert bytes back to values
            host: Redis server host
            port: Redis server port
            password: Optional password for authentication
            db: Redis database number
            key_prefix: Prefix for all keys (default: "pipeshub:kv:")
            connect_timeout: Connection timeout in seconds
        """
        logger.debug("Initializing Redis store")
        logger.debug("Configuration:")
        logger.debug("   - Host: %s", host)
        logger.debug("   - Port: %s", port)
        logger.debug("   - DB: %s", db)
        logger.debug("   - Key prefix: %s", key_prefix)

        self.serializer = serializer
        self.deserializer = deserializer
        self.key_prefix = key_prefix
        self._pubsub = None
        self._pubsub_task: Optional[asyncio.Task] = None
        self._pubsub_callback: Optional[Callable[[str], None]] = None
        self._watch_tasks: dict[str, asyncio.Task] = {}
        self._watchers: dict[str, List[tuple[Callable[[Optional[T]], None], str]]] = {}
        self._is_closing = False

        # Store connection parameters for reconnection and lazy client creation
        self._host = host
        self._port = port
        self._password = password
        self._db = db
        self._connect_timeout = connect_timeout
        self._client_options = ClientOptions(
            decode_responses=False,
            socket_timeout_seconds=connect_timeout,
            socket_connect_timeout_seconds=connect_timeout,
        )
        # Delegates connection construction to IRedisConnectionProvider (both
        # OSS modes -- standalone, generic cluster -- and any EE provider
        # registered via REDIS_MODE/REDIS_PROVIDER_MODULE) so this store
        # never constructs `redis.asyncio.Redis` itself.
        self._provider: "IRedisConnectionProvider" = get_redis_provider(
            RedisConnectionConfig.from_host_port(host=host, port=port, password=password, db=db)
        )
        # REDIS_KEY_NAMESPACE: applied inside this explicit key builder,
        # never as a client-level prefix -- that would silently miss `SCAN`
        # patterns and the pub/sub channel name below.
        namespace = self._provider.key_namespace
        self._key_namespace_prefix = f"{namespace}:" if namespace else ""

        # Per-thread Redis clients dict: thread_id → (client, event_loop_ref)
        # The event_loop_ref lets us detect stale clients bound to a closed
        # event loop (e.g. after asyncio.run() finishes in a thread pool).
        self._clients: dict[int, tuple["RedisClient", Optional[asyncio.AbstractEventLoop]]] = {}
        self._clients_lock = threading.Lock()

        logger.debug("Redis store initialized with lazy client creation")

    def _get_client(self) -> "RedisClient":
        """Get or create a Redis client for the current thread/event loop.

        This ensures each event loop has its own Redis client to avoid
        'Future attached to a different loop' errors. Stale clients whose
        event loop has been closed (e.g. after asyncio.run() finishes in a
        thread-pool thread) are automatically discarded and replaced.
        """
        thread_id = threading.get_ident()

        # Determine the current running event loop, if any
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        with self._clients_lock:
            if thread_id in self._clients:
                client, bound_loop = self._clients[thread_id]
                # Discard if the loop the client was created on has been closed,
                # or if a different loop is now running on this thread.
                loop_closed = bound_loop is not None and bound_loop.is_closed()
                loop_changed = (
                    current_loop is not None
                    and bound_loop is not None
                    and current_loop is not bound_loop
                )
                if loop_closed or loop_changed:
                    logger.debug(
                        "Discarding stale Redis client for thread %s "
                        "(loop_closed=%s, loop_changed=%s)",
                        thread_id,
                        loop_closed,
                        loop_changed,
                    )
                    del self._clients[thread_id]

            if thread_id not in self._clients:
                logger.debug("Creating new Redis client for thread %s", thread_id)
                client = self._provider.create_client(self._client_options)
                self._clients[thread_id] = (client, current_loop)

            return self._clients[thread_id][0]

    @property
    def client(self) -> Optional["RedisClient"]:
        """Expose the underlying Redis client for watchers and diagnostics."""
        return self._get_client()

    def _build_key(self, key: str) -> str:
        """Build the full Redis key: namespace + configured prefix + key."""
        return f"{self._key_namespace_prefix}{self.key_prefix}{key}"

    def _strip_prefix(self, key: str) -> str:
        """Strip the namespace + prefix from a Redis key."""
        full_prefix = f"{self._key_namespace_prefix}{self.key_prefix}"
        if key.startswith(full_prefix):
            return key[len(full_prefix):]
        return key

    async def health_check(self) -> bool:
        """
        Check if the Redis connection is healthy.

        Returns:
            True if connection is healthy, False otherwise.
        """
        try:
            result = await self._get_client().ping()
            return result is True
        except Exception as e:
            logger.error("Redis health check failed: %s", error_text(e))
            return False

    async def wait_for_connection(self, timeout: float = 60.0) -> bool:
        """
        Wait for Redis connection to be established with retries.

        Args:
            timeout: Maximum time to wait for connection in seconds.

        Returns:
            True if connection was established, False if timeout reached.
        """
        loop = asyncio.get_running_loop()
        start_time = loop.time()
        retry_count = 0
        base_delay = RETRY_BASE_DELAY

        while (loop.time() - start_time) < timeout:
            try:
                result = await self._get_client().ping()
                if result is True:
                    logger.info("Redis connection established successfully")
                    return True
            except Exception as e:
                retry_count += 1
                delay = min(base_delay * (2 ** (retry_count - 1)), RETRY_MAX_DELAY)
                remaining = timeout - (loop.time() - start_time)

                if remaining <= 0:
                    break

                logger.warning(
                    "Redis connection attempt %d failed: %s. Retrying in %.1f seconds...",
                    retry_count,
                    error_text(e),
                    min(delay, remaining),
                )
                await asyncio.sleep(min(delay, remaining))

        logger.error("Failed to establish Redis connection within %.1f seconds", timeout)
        return False

    async def create_key(
        self, key: str, value: T, overwrite: bool = True, ttl: Optional[int] = None
    ) -> bool:
        """Create a new key in Redis."""
        full_key = self._build_key(key)
        logger.debug("Creating key in Redis: %s (original: %s)", full_key, key)

        try:
            serialized_value = self.serializer(value)

            if overwrite:
                if ttl:
                    await self._get_client().set(full_key, serialized_value, ex=ttl)
                else:
                    await self._get_client().set(full_key, serialized_value)
            else:
                # Use nx=True for atomic "set if not exists"
                was_set = await self._get_client().set(
                    full_key, serialized_value, ex=ttl, nx=True
                )
                if not was_set:
                    logger.debug(
                        "Key '%s' already exists, skipping creation as overwrite is False.", key
                    )
                    return False  # Key was not created (already exists)

            logger.debug("Key created successfully")

            # Notify watchers
            await self._notify_watchers(key, value)

            return True

        except Exception as e:
            raise ConnectionError(f"Failed to create key: {e}") from e

    async def update_value(
        self, key: str, value: T, ttl: Optional[int] = None
    ) -> None:
        """Update the value for an existing key."""
        full_key = self._build_key(key)
        logger.debug("Updating key: %s (original: %s)", full_key, key)

        try:
            serialized_value = self.serializer(value)

            # Use xx=True for atomic "set if exists"
            result = await self._get_client().set(
                full_key, serialized_value, ex=ttl, xx=True
            )

            if not result:
                raise KeyError(f'Key "{key}" does not exist.')

            logger.debug("Key updated successfully")

            # Notify watchers
            await self._notify_watchers(key, value)

        except KeyError:
            raise
        except Exception as e:
            raise ConnectionError(f"Failed to update key: {e}") from e

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> Optional[T]:
        """Get value for key from Redis."""
        full_key = self._build_key(key)
        logger.debug("Getting key from Redis: %s (original: %s)", full_key, key)

        try:
            value_bytes = await self._get_client().get(full_key)

            if value_bytes is None:
                logger.debug("No value found for key")
                return None

            try:
                deserialized = self.deserializer(value_bytes)
                # Present bytes that deserialize to nothing could not be read:
                # the factory deserializer answers None for bytes that are not
                # valid UTF-8 instead of raising, so the decode handler below
                # never sees them. Empty bytes are how None is stored, and stay
                # absent.
                if deserialized is None and value_bytes and raise_on_error:
                    raise StoredValueUnreadable("Failed to get key: stored value could not be decoded")
                return deserialized
            except json.JSONDecodeError as e:
                # A stored value that cannot be read is not an absent one.
                # Surfaces as ConnectionError via the handler below, as every
                # failed read from this store does.
                if raise_on_error:
                    raise StoredValueUnreadable("Failed to get key: stored value could not be decoded") from e
                logger.error("Failed to deserialize value: %s", error_text(e))
                return None

        except StoredValueUnreadable:
            raise
        except Exception as e:
            raise ConnectionError(f"Failed to get key: {e}") from e

    async def get_keys(self, keys: list[str]) -> "dict[str, Optional[T]]":
        """All of ``keys`` in one round trip: a pipeline of GETs, not MGET, which a cluster refuses across slots (CROSSSLOT)."""
        wanted = list(dict.fromkeys(keys))
        if not wanted:
            return {}
        try:
            async with self._get_client().pipeline(transaction=False) as pipe:
                for key in wanted:
                    pipe.get(self._build_key(key))
                values = await pipe.execute()
        except Exception as e:
            raise ConnectionError(f"Failed to get keys: {e}") from e
        found: dict[str, Optional[T]] = {}
        for key, value_bytes in zip(wanted, values):
            try:
                found[key] = None if value_bytes is None else self.deserializer(value_bytes)
            except json.JSONDecodeError:
                logger.error("Failed to deserialize value")
                found[key] = None
        return found

    async def get_raw(self, key: str) -> Optional[bytes]:
        try:
            return await self._get_client().get(self._build_key(key))
        except Exception as e:
            raise ConnectionError(f"Failed to read key: {e}") from e

    async def _guard_keys(self, client: object, guard: Optional[WriteGuard]) -> "tuple[list[str], list[bytes]] | None":
        """The guard's extra key and argument for the scripts; ``None`` when the guard no longer holds.

        On Redis Cluster the guard key is in another hash slot, so a two-key script is refused (CROSSSLOT): there the
        guard is read just before the single-key script, which leaves a window of one round trip (recorded with the
        key fence's limits). Standalone Redis checks it inside the script."""
        if guard is None:
            return [], []
        if self._provider.is_cluster:
            current = await client.get(self._build_key(guard[0]))
            return ([], []) if current == guard[1] else None
        return [self._build_key(guard[0])], [guard[1]]

    async def compare_and_set(
        self, key: str, expected_raw: Optional[bytes], new_value: T, *, guard: Optional[WriteGuard] = None
    ) -> bool:
        full_key = self._build_key(key)
        try:
            client = self._get_client()
            extra = await self._guard_keys(client, guard)
            if extra is None:
                return False
            result = await client.register_script(_CAS_SCRIPT)(
                keys=[full_key, *extra[0]],
                args=[
                    expected_raw if expected_raw is not None else b"",
                    bytes(new_value) if isinstance(new_value, RawBytes) else self.serializer(new_value),
                    "1" if expected_raw is None else "0",
                    *extra[1],
                ],
            )
        except Exception as e:
            raise ConnectionError(f"Failed to compare-and-set key: {e}") from e
        if int(result) != 1:
            return False
        await self._notify_watchers(key, new_value)
        return True

    async def compare_and_delete(self, key: str, expected_raw: bytes, *, guard: Optional[WriteGuard] = None) -> bool:
        try:
            client = self._get_client()
            extra = await self._guard_keys(client, guard)
            if extra is None:
                return False
            result = await client.register_script(_CAS_DELETE_SCRIPT)(
                keys=[self._build_key(key), *extra[0]], args=[expected_raw, *extra[1]],
            )
        except Exception as e:
            raise ConnectionError(f"Failed to compare-and-delete key: {e}") from e
        if int(result) != 1:
            return False
        await self._notify_watchers(key, None)
        return True

    async def delete_key(self, key: str) -> bool:
        """Delete a key from Redis."""
        full_key = self._build_key(key)
        logger.debug("Deleting key: %s (original: %s)", full_key, key)

        try:
            result = await self._get_client().delete(full_key)

            if result > 0:
                # Notify watchers about deletion
                await self._notify_watchers(key, None)

            return result > 0

        except Exception as e:
            raise ConnectionError(f"Failed to delete key: {e}") from e

    async def get_all_keys(self) -> List[str]:
        """Get all keys from Redis with the configured prefix."""
        logger.debug("Getting all keys from Redis")

        try:
            pattern = _GLOB_SPECIAL.sub(r"\\\1", f"{self._key_namespace_prefix}{self.key_prefix}") + "*"
            keys = []

            async for key in self._get_client().scan_iter(match=pattern, count=_SCAN_COUNT):
                # Decode if bytes
                if isinstance(key, bytes):
                    key = key.decode("utf-8")
                keys.append(self._strip_prefix(key))

            logger.debug("Found %d keys: %s", len(keys), keys)
            return keys

        except Exception as e:
            raise ConnectionError(f"Failed to get all keys: {e}") from e

    async def _notify_watchers(self, key: str, value: Optional[T]) -> None:
        """Notify all watchers of a key about value changes."""
        if key in self._watchers:
            for callback, watch_id in self._watchers[key]:
                try:
                    callback(value)
                except Exception as e:
                    logger.error("Error in watcher callback: %s", error_text(e))

    async def watch_key(
        self,
        key: str,
        callback: Callable[[Optional[T]], None],
        error_callback: Optional[Callable[[Exception], None]] = None,
        watch_id: Optional[str] = None,
    ) -> str:
        """
        Watch a key for changes and execute callbacks when changes occur.

        Note: Redis doesn't have native watch support like etcd, so this
        implementation uses in-memory callbacks that are triggered on
        create/update/delete operations through this store instance.
        For cross-process notifications, consider using Redis Pub/Sub.

        Args:
            key: The key to watch.
            callback: Function to call when the value changes.
            error_callback: Optional function to call when errors occur.
            watch_id: Optional unique identifier for this watch. If not provided,
                a UUID is generated. Callers may pass a custom ID for consistency
                across restarts or when registering the same callback multiple times.
        """
        logger.debug("Setting up watch for key: %s", key)
        resolved_watch_id = watch_id if watch_id is not None else uuid.uuid4().hex

        if key not in self._watchers:
            self._watchers[key] = []

        self._watchers[key].append((callback, resolved_watch_id))
        logger.debug("Watch setup complete. ID: %s", resolved_watch_id)

        return resolved_watch_id

    async def cancel_watch(self, key: str, watch_id: str) -> None:
        """Cancel a watch for a key."""
        logger.debug("Canceling watch for key: %s, watch_id: %s", key, watch_id)

        if key in self._watchers:
            self._watchers[key] = [
                (cb, wid) for cb, wid in self._watchers[key] if wid != watch_id
            ]
            if not self._watchers[key]:
                del self._watchers[key]
            logger.debug("Watch canceled successfully")

    async def list_keys_in_directory(self, directory: str) -> List[str]:
        """List all keys under a specific directory prefix."""
        # Ensure directory ends with appropriate separator
        prefix = directory if directory.endswith("/") else f"{directory}/"
        # A literal *, ?, [ or ] in a key path must not act as a wildcard.
        pattern = _GLOB_SPECIAL.sub(r"\\\1", f"{self._key_namespace_prefix}{self.key_prefix}{prefix}") + "*"
        logger.debug("Listing keys in directory")

        try:

            keys = []
            async for key in self._get_client().scan_iter(match=pattern, count=_SCAN_COUNT):
                if isinstance(key, bytes):
                    key = key.decode("utf-8")
                keys.append(self._strip_prefix(key))

            logger.debug("Found %d keys in directory", len(keys))
            return keys

        except Exception as e:
            raise ConnectionError(f"Failed to list keys in directory: {e}") from e

    async def close(self) -> None:
        """Clean up resources and close connection."""
        logger.debug("Closing Redis store")

        # Set closing flag to stop reconnection attempts
        self._is_closing = True

        # Cancel Pub/Sub task (may be on a different event loop if started from a background thread)
        if self._pubsub_task and not self._pubsub_task.done():
            self._pubsub_task.cancel()
            try:
                await self._pubsub_task
            except (asyncio.CancelledError, RuntimeError):
                # RuntimeError if the task belongs to a different event loop
                pass
        self._pubsub_task = None
        self._pubsub_callback = None

        # Cancel all watch tasks
        for task in self._watch_tasks.values():
            task.cancel()
        self._watch_tasks.clear()
        self._watchers.clear()

        # Close all Redis connections (one per thread/event loop).
        # Snapshot and clear under the lock, then await outside the lock so
        # we never hold a threading.Lock across an await (deadlock risk).
        with self._clients_lock:
            clients_to_close = list(self._clients.items())
            self._clients.clear()
        for thread_id, (client, owner) in clients_to_close:
            await self._close_client(thread_id, client, owner)
        logger.debug("Redis store closed successfully")

    async def _close_client(
        self, thread_id: int, client: "RedisClient", owner: Optional[asyncio.AbstractEventLoop],
    ) -> None:
        """Close one client on the event loop that opened its connections; from any other loop the close fails
        ("attached to a different loop") and the connections stay open. Never raises.

        A loop that has stopped can run no close, and its connections cannot be used again: the client is only dropped.
        """
        elsewhere = owner is not None and owner is not asyncio.get_running_loop()
        if elsewhere and not owner.is_running():
            logger.debug("Dropped the Redis client of thread %s: its event loop has stopped", thread_id)
            return
        try:
            if elsewhere:
                closing = client.close()
                try:
                    handed = asyncio.run_coroutine_threadsafe(closing, owner)
                except RuntimeError:  # the loop closed since the check
                    closing.close()
                    return
                closed = asyncio.wrap_future(handed)
                try:
                    # Bounded: a loop that is busy, or stops before it runs the close, must not hold up the shutdown.
                    # ``wait`` raises only the caller's own cancellation, never one by the other loop (it is shutting down).
                    done, _ = await asyncio.wait({closed}, timeout=_CLOSE_ELSEWHERE_TIMEOUT_S)
                finally:
                    handed.cancel()  # does nothing once it is done
                if not done:
                    raise TimeoutError("its event loop did not run the close in time")
                if closed.cancelled():
                    raise RuntimeError("its event loop cancelled the close")
                closed.result()
            else:
                await client.close()
            logger.debug("Closed Redis client for thread %s", thread_id)
        except Exception as e:
            logger.warning("Error closing Redis client for thread %s: %s", thread_id, error_text(e))

    # -------------------------------------------------------------------------
    # Pub/Sub methods for cache invalidation across processes
    # -------------------------------------------------------------------------

    CACHE_INVALIDATION_CHANNEL = "pipeshub:cache:invalidate"

    def _invalidation_channel(self) -> str:
        """Namespaced channel name: two deployments sharing one Redis
        (or MemoryDB) endpoint must not invalidate each other's caches."""
        return f"{self._key_namespace_prefix}{self.CACHE_INVALIDATION_CHANNEL}"

    async def publish_cache_invalidation(self, key: str) -> None:
        """Publish a cache invalidation message for the given key."""
        retry_count = 0
        max_retries = 3
        base_delay = 0.1

        while retry_count < max_retries:
            try:
                # Through the provider, not `_get_client().publish()`: async
                # RedisCluster has no such method (see IRedisConnectionProvider.publish).
                await self._provider.publish(self._invalidation_channel(), key)
                logger.debug("Published cache invalidation for key: %s", key)
                return
            except Exception as e:
                retry_count += 1
                if retry_count >= max_retries:
                    logger.error(
                        "Failed to publish cache invalidation for key %s after %d attempts: %s",
                        key,
                        max_retries,
                        error_text(e),
                    )
                    return
                delay = base_delay * (2 ** (retry_count - 1))
                logger.warning(
                    "Publish cache invalidation failed for key %s, retrying in %.1fs: %s",
                    key,
                    delay,
                    error_text(e),
                )
                await asyncio.sleep(delay)

    async def subscribe_cache_invalidation(
        self, callback: Callable[[str], None]
    ) -> asyncio.Task:
        """
        Subscribe to cache invalidation messages with automatic reconnection.

        Args:
            callback: Function to call with the invalidated key when a message is received.

        Returns:
            The subscription task that can be cancelled to stop listening.
        """
        logger.debug("Setting up cache invalidation subscription")

        # Store callback for potential reconnection
        self._pubsub_callback = callback

        async def _listen_with_retry() -> None:
            retry_count = 0
            max_retry_delay = RETRY_MAX_DELAY
            base_delay = RETRY_BASE_DELAY
            subscribed_before = False

            while not self._is_closing:
                pubsub = None
                pubsub_client = None
                try:
                    # `provider.create_pubsub_client()`, not `self._get_client()`
                    # (R13): SUBSCRIBE puts a connection into subscriber mode
                    # where it can serve nothing else, and async
                    # `RedisCluster.pubsub()` has no usable equivalent. The
                    # provider hands back a dedicated connection to one node --
                    # regular (non-sharded) PUBLISH still propagates
                    # cluster-wide, so a subscriber on any node sees every
                    # invalidation.
                    pubsub_client = self._provider.create_pubsub_client()
                    pubsub = pubsub_client.pubsub()
                    await pubsub.subscribe(self._invalidation_channel())
                    logger.info("Subscribed to cache invalidation channel")
                    retry_count = 0  # Reset retry count on successful connection

                    async for message in pubsub.listen():
                        if self._is_closing:
                            break
                        if message["type"] == "subscribe":
                            if subscribed_before:
                                # Messages published while no connection was subscribed are lost: tell this process's
                                # listeners to drop everything, not every process's (the sentinel is not published).
                                logger.info("Re-subscribed to cache invalidation channel; dropping every cached value")
                                try:
                                    callback(CLEAR_ALL)
                                except Exception as e:
                                    logger.error("Error in cache invalidation callback: %s", error_text(e))
                            subscribed_before = True
                        elif message["type"] == "message":
                            key = message["data"]
                            if isinstance(key, bytes):
                                key = key.decode("utf-8")
                            logger.debug("Received cache invalidation for key: %s", key)
                            try:
                                callback(key)
                            except Exception as e:
                                logger.error("Error in cache invalidation callback: %s", error_text(e))

                except asyncio.CancelledError:
                    logger.debug("Cache invalidation subscription cancelled")
                    break
                except Exception as e:
                    if self._is_closing:
                        break

                    retry_count += 1
                    # Calculate delay with exponential backoff and jitter
                    delay = min(base_delay * (2 ** (retry_count - 1)), max_retry_delay)
                    # Add some jitter to prevent thundering herd
                    delay = delay * (0.5 + random.random())

                    logger.warning(
                        "Redis Pub/Sub connection lost: %s. Reconnecting in %.1f seconds (attempt %d)...",
                        error_text(e),
                        delay,
                        retry_count,
                    )

                    try:
                        await asyncio.sleep(delay)
                    except asyncio.CancelledError:
                        break
                finally:
                    if pubsub:
                        try:
                            await pubsub.unsubscribe(self._invalidation_channel())
                            await pubsub.close()
                        except Exception:
                            pass  # Ignore errors during cleanup
                    if pubsub_client is not None:
                        # The pub/sub connection is this loop's alone, so it is
                        # closed here rather than left for provider shutdown --
                        # a reconnect would otherwise leak one per attempt.
                        try:
                            await pubsub_client.aclose()
                        except Exception:
                            pass

            logger.debug("Pub/Sub listener loop exited")

        task = spawn_detached(_listen_with_retry())
        self._pubsub_task = task
        return task

    # -- KeyValueStore cross-process notification interface (R15) -----------

    async def subscribe_changes(
        self, callback: Callable[[str], None], *, keys: Collection[str] | None = None
    ) -> asyncio.Task:
        # One channel carries every key; a component's ACL user may subscribe to it (ADR-KEY-02 D3).
        return await self.subscribe_cache_invalidation(callback)

    async def publish_change(self, key: str) -> None:
        await self.publish_cache_invalidation(key)

    async def unsubscribe_changes(self, handle: object) -> None:
        if isinstance(handle, asyncio.Task) and not handle.done():
            handle.cancel()
