# src/config/configuration_service.py
import asyncio
import ipaddress
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from urllib.parse import urlsplit, urlunsplit

import dotenv
from cachetools import LRUCache, TTLCache

from app.config.constants.service import (
    RedisDefaults,
    RedisEnv,
    config_node_constants,
)
from app.config.key_value_store import KeyValueStore
from app.services.messaging.config import RedisConfig
from app.services.redis.config import key_namespace_from_env
from app.utils.encryption.component_key import (
    COMPONENT_DOCUMENTS,
    component_identity,
    process_cipher_key,
)
from app.utils.encryption.encryption_service import EncryptionService
from app.utils.logging_fields import log_event

_ = dotenv.load_dotenv(dotenv.find_dotenv(usecwd=True))

# Published now and then by readers that need to know the change subscription still delivers (``change_feed_seen_at``).
# Every process drops nothing for it: no value is stored under it.
CHANGE_HEARTBEAT_KEY = "/system/config-change-heartbeat"

# The keys ``get_config`` was asked for in this context while ``recording_reads`` is open.
_recorded_reads: ContextVar[set[str] | None] = ContextVar("config_recorded_reads", default=None)


class recording_reads:
    """The keys every ``get_config`` in this context asks for (cache hits included) until the block ends: what an
    answer computed from them depends on, so a change notification for one of them says the answer may have changed."""

    def __enter__(self) -> set[str]:
        self._keys: set[str] = set()
        self._token = _recorded_reads.set(self._keys)
        return self._keys

    def __exit__(self, *_exc: object) -> None:
        _recorded_reads.reset(self._token)


# Upper bound on how long close() waits for the watch thread to hand over the
# Pub/Sub state lock before giving up and cancelling anyway.
_PUBSUB_LOCK_TIMEOUT_SECONDS = 5.0


#: The endpoints document is written by the Node app with the address it listens on from its own pod ("http://localhost:3001").
#: A pod that runs no Node (a parsing pod) reads the same document and would call itself; the chart gives such a pod the
#: application Service's address in this variable, and these entries follow it. Pods that run Node leave it unset.
#: A value the configuration store holds (a JSON document, or a scalar from the environment fallback).
ConfigValue = str | int | float | bool | dict | list | None

NODE_ENDPOINT_ENV = "PIPESHUB_NODE_ENDPOINT"
NODE_SERVED_ENDPOINTS = ("nodejs", "iam", "cm", "storage", "es", "tokenBackend")


_METADATA_ADDRESSES = frozenset({ipaddress.ip_address("fd00:ec2::254")})
_DNS_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _refusal_reason(raw: str) -> str | None:
    """Why *raw* is not an acceptable http(s) origin, or None when it is. The text never quotes the value (it may hold a password)."""
    # urlsplit drops tabs and newlines and trims spaces, so it would accept a string it did not parse as given.
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in raw):
        return "it contains whitespace or a control character"
    try:
        parts = urlsplit(raw)
        _ = parts.port  # raises on a port that is not 0-65535
    except ValueError:
        return "it is not a valid URL or its port is out of range"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "it is not an http(s) URL with a host"
    if "@" in parts.netloc:
        return "it carries user information"
    if parts.query or parts.fragment or "?" in raw or "#" in raw:
        return "it carries a query or fragment"
    if parts.path.strip("/"):
        return "it carries a path"
    if parts.netloc.endswith(":"):
        return "it has an empty port"
    host = parts.hostname
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A name. A strict check: dotted labels of letters, digits and hyphens, and a last label that is not a number
        # (the resolver reads "2852039166", "0x7f.0.0.1" and "127.1" as IPv4 addresses, which this parser would not see).
        labels = host.rstrip(".").split(".")
        if not all(_DNS_LABEL.match(label) for label in labels) or len(host) > 253:
            return "its host is not a valid name or address"
        if labels[-1].isdigit() or re.fullmatch(r"0[xX][0-9A-Fa-f]*", labels[-1]):
            return "its host is a non-canonical IP address form"
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.scope_id:
        # A zone makes the address compare unequal to its unscoped form, so the metadata check below would miss it; the
        # chart refuses a zone too.
        return "its IPv6 host carries a zone"
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.is_link_local or address.is_unspecified or address.is_multicast or address in _METADATA_ADDRESSES:
        return "its host is a link-local, unspecified, multicast or metadata address"
    return None


def _acceptable_node_endpoint(raw: str) -> bool:
    return _refusal_reason(raw) is None


def node_endpoint_override(logger: logging.Logger | None = None, announced: set[tuple[str, str]] | None = None) -> str | None:
    """The address in ``PIPESHUB_NODE_ENDPOINT``; None when it is unset, or not an acceptable origin (warned about).

    *announced* is the caller's record of what it has already logged: a refused value is warned about once, and an
    accepted one is named once (its host, so an operator can see where the pod sends its Node calls)."""
    raw = os.environ.get(NODE_ENDPOINT_ENV, "").strip()
    if not raw:
        return None
    reason = _refusal_reason(raw)
    if reason is not None:
        if logger is not None and (announced is None or ("refused", raw) not in announced):
            if announced is not None:
                announced.add(("refused", raw))
            # The reason is fixed text; the refused value may hold credentials and is never logged.
            log_event(logger, "node_endpoint.override_refused", level=logging.WARNING, variable=NODE_ENDPOINT_ENV, reason=reason)
        return None
    url = raw.rstrip("/")
    if logger is not None and announced is not None and ("used", url) not in announced:
        announced.add(("used", url))
        log_event(logger, "node_endpoint.override_used", variable=NODE_ENDPOINT_ENV, endpoint_host=urlsplit(url).netloc)
    return url


def _origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an http(s) URL without user information; None for anything else."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        return None
    return parts.scheme, parts.hostname.lower(), port or (443 if parts.scheme == "https" else 80)


def with_node_endpoint(document: ConfigValue, url: str) -> ConfigValue:
    """A copy of the endpoints document with the Node-served entries at ``url`` (the argument may be a cache entry)."""
    if document is not None and not isinstance(document, dict):
        return document
    merged = {k: dict(v) if isinstance(v, dict) else v for k, v in (document or {}).items()}
    for name in NODE_SERVED_ENDPOINTS:
        entry = merged.get(name)
        merged[name] = {**(entry if isinstance(entry, dict) else {}), "endpoint": url}
    return merged



# How stale the cached endpoints document may be when rewrite_node_served_url compares a signed URL's origin with it.
_STORED_ORIGIN_MAX_AGE_S = 60.0

class ConfigurationService:
    """Service to manage configuration using etcd or Redis store with caching."""

    def __init__(self, logger, key_value_store: KeyValueStore) -> None:
        # Every service builds this at start-up, so a namespace Redis Cluster cannot hash stops the process here, whatever store it uses.
        key_namespace_from_env()
        self.logger = logger
        self.logger.debug("🔧 Initializing ConfigurationService")

        # The platform cipher's key (ADR-KEY-02): HKDF of SECRET_KEY, or of this component's own key on the
        # sandbox plane, which never holds SECRET_KEY.
        hex_key = process_cipher_key()
        # On the sandbox plane the component's Redis user may read only these keys (ADR-KEY-02); any other key is
        # answered as absent here rather than refused by Redis, so its default (an env fallback) applies quietly.
        identity = component_identity()
        self._component_keys: frozenset[str] | None = (
            None if identity is None else frozenset({COMPONENT_DOCUMENTS[identity[0]]})
        )
        # R38IDENT-FU-10: a component's endpoints are the ones Node sealed into its document. The plain document is
        # writable by any holder of the store's default login, which could otherwise redirect the gateways.
        self._sealed_endpoints_in: str | None = None if identity is None else COMPONENT_DOCUMENTS[identity[0]]

        self.encryption_service = EncryptionService.get_instance(
            "aes-256-gcm", hex_key, logger
        )
        self.logger.debug("🔐 Initialized EncryptionService")

        # Initialize LRU cache
        # On the PostgreSQL key-value store a change made by another process arrives by NOTIFY. A notification can be lost (a dropped
        # connection, a pooler with no direct address), so the cache also expires: a stale value lives at most this long.
        if os.getenv("KV_STORE_TYPE", "").lower() == "postgres":
            self.cache = TTLCache(maxsize=1000, ttl=float(os.getenv("CONFIG_CACHE_TTL_SECONDS", "60")))
        else:
            self.cache = LRUCache(maxsize=1000)
        # LRUCache is not thread-safe (even a read reorders it), and it is used from every
        # event loop's thread plus the watch thread. Never hold this across an await.
        self._cache_lock = threading.Lock()
        # When each cached value was stored (monotonic seconds), for ``max_age_seconds``.
        self._cached_at: dict[str, float] = {}
        # Bumped whenever a key's cached copy stops being trustworthy (an invalidation, a clear, a local write or
        # delete). A read keeps what it fetched only if nothing was bumped during its await: otherwise a slow read
        # that started before another process saved the key would put the old value back with a fresh timestamp.
        self._generation: dict[str, int] = {}
        self._generation_all = 0
        self.logger.debug("📦 Initialized LRU cache with max size 1000")

        self.store = key_value_store

        # Event loop the watch thread runs on (any backend).
        self._pubsub_loop: asyncio.AbstractEventLoop | None = None
        self._stopping = False
        # Serializes "check _stopping and create _change_subscription" (in
        # the watch thread) against "check _change_subscription and cancel
        # it" (in close()), so close() can never race ahead to store.close()
        # while the watch thread is still about to subscribe on it. See
        # close() and watch_worker().
        self._pubsub_state_lock = threading.Lock()

        # Opaque handle returned by store.subscribe_changes(), passed to
        # store.unsubscribe_changes() on close(). Replaces the separate
        # etcd-watch-id / Pub/Sub-task fields that used to require branching
        # on KV_STORE_TYPE to know which one to cancel (R15).
        self._change_subscription: object | None = None
        # Called with every changed key after the cache drops it (from the watch thread): must be quick and not block.
        self._change_listeners: list[Callable[[str], None]] = []
        # When the change subscription last delivered anything (monotonic seconds); None: never.
        self._change_seen_at: float | None = None

        # Start watching for cross-process invalidation, regardless of
        # backend: every KeyValueStore implements subscribe_changes(),
        # defaulting to a no-op for backends with nothing to notify.
        self._start_watch()

        self.logger.debug("✅ ConfigurationService initialized successfully")

    async def get_config(self, key: str, default: ConfigValue = None, use_cache: bool = False, *, raise_on_error: bool = False, keep_in_cache: bool = True, max_age_seconds: float | None = None) -> ConfigValue:
        """Get a configuration value (see ``_get_config_stored``); the Node-served endpoints follow ``PIPESHUB_NODE_ENDPOINT``."""
        value = await self._get_config_stored(
            key, default, use_cache=use_cache, raise_on_error=raise_on_error, keep_in_cache=keep_in_cache, max_age_seconds=max_age_seconds,
        )
        if key == config_node_constants.ENDPOINTS.value and getattr(self, "_sealed_endpoints_in", None) is None:
            url = node_endpoint_override(self.logger, self._announced())
            if url is not None:
                return with_node_endpoint(value, url)
        return value

    def _announced(self) -> set[tuple[str, str]]:
        announced: set[tuple[str, str]] | None = getattr(self, "_node_override_announced", None)
        if announced is None:
            announced = self._node_override_announced = set()
        return announced

    async def rewrite_node_served_url(self, url: str) -> str:
        """*url* with its origin replaced by ``PIPESHUB_NODE_ENDPOINT`` when, and only when, it is the origin the Node app
        itself signs file URLs with: the *stored* ``storage`` endpoint (``http://localhost:3001`` on local storage).

        A pod that runs no Node would otherwise PUT and GET its own loopback. A URL on any other origin (an S3 or Azure
        URL, or a host an attacker put in a reply) is returned unchanged, and nothing here follows a host it was not
        configured with: the target is the operator's override, the trigger is the stored value."""
        if getattr(self, "_sealed_endpoints_in", None) is not None:
            return url
        override = node_endpoint_override()
        if override is None:
            return url
        # Bounded in age: a missed invalidation must not keep comparing against an old storage origin.
        stored = await self._get_config_stored(
            config_node_constants.ENDPOINTS.value, None, use_cache=True, max_age_seconds=_STORED_ORIGIN_MAX_AGE_S,
        )
        entry = stored.get("storage") if isinstance(stored, dict) else None
        signed_with = entry.get("endpoint") if isinstance(entry, dict) else None
        wanted = _origin(signed_with) if isinstance(signed_with, str) else None
        if wanted is None or _origin(url) != wanted or _origin(override) == wanted:
            return url
        if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
            return url  # urlsplit drops tabs and newlines and trims spaces: what it parses is not the string that was signed
        parts, target = urlsplit(url), urlsplit(override)
        # Rebuilt from parsed parts, never spliced by offset: only the origin changes.
        return urlunsplit((target.scheme, target.netloc, parts.path, parts.query, parts.fragment))

    async def _get_config_stored(self, key: str, default: ConfigValue = None, *, use_cache: bool = False, raise_on_error: bool = False, keep_in_cache: bool = True, max_age_seconds: float | None = None) -> ConfigValue:
        """Get configuration value with LRU cache and environment variable fallback.

        `use_cache=True` is safe for org-level config: writes from any process
        publish an invalidation for the key, and the Node.js admin API — which
        owns most of these blobs — publishes to the same channel with the same
        key string (`keyValueStore.service.ts::publishCacheInvalidation`). Do
        NOT cache credential paths whose tokens are refreshed out of band.

        `raise_on_error=True` re-raises a store failure instead of answering
        `default`. By default "could not read the store" and "the key is not
        set" give the same answer, which is wrong for a caller that acts on
        absence -- a delete that reads an empty list as "nothing to delete".

        `keep_in_cache=False` leaves the LRU alone, for keys that are many, large or
        short-lived (MCP tool catalogs) and would push org config out of it.

        `max_age_seconds` bounds how stale a cache hit may be: an older entry is
        read from the store again. Invalidations still drop entries at once; the
        bound covers the case where the subscription that delivers them died, for
        a key that is acted on (the artifact flags).
        """
        if (recorded := _recorded_reads.get()) is not None:
            recorded.add(key)
        sealed_in = getattr(self, "_sealed_endpoints_in", None)
        if sealed_in is not None and key == config_node_constants.ENDPOINTS.value:
            document = await self.get_config(
                sealed_in, use_cache=use_cache, raise_on_error=raise_on_error, max_age_seconds=max_age_seconds
            )
            endpoints = document.get("endpoints") if isinstance(document, dict) else None
            return endpoints if isinstance(endpoints, dict) else default
        if not self._may_read(key):
            return default
        try:
            with self._cache_lock:
                read_from = self._generation_of(key)
            # A value is as old as the moment its read began: a store that answers slowly must not make it look fresh.
            read_started = time.monotonic()
            # Check cache first
            if use_cache:
                with self._cache_lock:
                    fresh = max_age_seconds is None or (
                        time.monotonic() - self._cached_at.get(key, float("-inf")) <= max_age_seconds
                    )
                    if key in self.cache and fresh:
                        # Not the key: cached entries hold credentials, and nothing derived
                        # from them belongs in a log line.
                        self.logger.debug("📦 Config cache hit")
                        return self.cache[key]

            # Only passed when set, so the default call is unchanged for every
            # store and test double; the encrypted stores swallow a failed read
            # into None unless asked, which reads here as a missing key.
            if raise_on_error:
                value = await self.store.get_key(key, raise_on_error=True)
            else:
                value = await self.store.get_key(key)
            if value is None:
                # Try environment variable fallback for specific services
                env_fallback = self._get_env_fallback(key)
                # No key in these two lines either, for the same reason as the
                # cache hit above.
                if env_fallback is not None:
                    self.logger.debug("📦 Using environment variable fallback for a config key")
                    with self._cache_lock:
                        self._remember_unless_changed(key, env_fallback, read_from, read_started)
                    return env_fallback

                self.logger.debug("📦 Config cache miss")
                return default
            if keep_in_cache:
                with self._cache_lock:
                    self._remember_unless_changed(key, value, read_from, read_started)
            return value
        except Exception as e:
            # Imported here: at top level it cycles (error_class -> base_client -> jwt -> this module).
            from app.utils.error_class import log_failure, retry_later

            # A store that cannot answer is a WARNING; anything else is ERROR. A caller that logs the raised
            # error again with log_failure gets DEBUG: the failure has its one line here.
            log_failure(
                self.logger, "config.read_failed", e, include_error_text=False, config_path=key,
                level=logging.WARNING if retry_later(e) else logging.ERROR,
            )
            if raise_on_error:
                raise
            # Try environment variable fallback on error
            env_fallback = self._get_env_fallback(key)
            if env_fallback is not None:
                # The error line above already names the key.
                self.logger.debug("📦 Using environment variable fallback after the error")
                return env_fallback
            return default

    def _remember(self, key: str, value: object) -> None:
        """Cache *value* this process just wrote; the caller holds ``_cache_lock``. A read still in flight for the
        key started before this value existed, so it must not replace it."""
        self._bump(key)
        self.cache[key] = value
        self._cached_at[key] = time.monotonic()

    def _generation_of(self, key: str) -> tuple[int, int]:
        """The key's invalidation generation; the caller holds ``_cache_lock``."""
        # getattr: a test double built without ``__init__`` still reads and caches.
        return getattr(self, "_generation_all", 0), getattr(self, "_generation", {}).get(key, 0)

    def _bump(self, key: str | None) -> None:
        """Mark the key's cached copy (every key's for ``None``) as changed; the caller holds ``_cache_lock``."""
        if key is None:
            self._generation_all = getattr(self, "_generation_all", 0) + 1
        else:
            generation = self.__dict__.setdefault("_generation", {})
            generation[key] = generation.get(key, 0) + 1

    def _remember_unless_changed(
        self, key: str, value: object, read_from: tuple[int, int], read_started: float
    ) -> None:
        """Cache what a read fetched, stamped with when the read began, unless the key was invalidated while it was
        being read (the value is still returned to that caller, just not kept); the caller holds ``_cache_lock``. The
        start stamp keeps ``max_age_seconds`` a bound on how old a value is, even when a change notification was lost
        and the read was slow."""
        if self._generation_of(key) != read_from:
            return
        self.cache[key] = value
        self._cached_at[key] = read_started

    def _get_env_fallback(self, key: str) -> dict | None:
        """Get environment variable fallback for specific configuration keys"""
        if key == config_node_constants.KAFKA.value:
            # Kafka configuration fallback
            kafka_brokers = os.getenv("KAFKA_BROKERS")
            if kafka_brokers:
                brokers_list = [broker.strip() for broker in kafka_brokers.split(",")]
                config = {
                    "host": brokers_list[0].split(":")[0] if ":" in brokers_list[0] else brokers_list[0],
                    "port": int(brokers_list[0].split(":")[1]) if ":" in brokers_list[0] else 9092,
                    "topic": "records",
                    "bootstrap_servers": brokers_list,
                    "brokers": brokers_list,
                    "ssl": os.getenv("KAFKA_SSL", "").lower() == "true"
                }
                # Add SASL config if username is provided
                kafka_username = os.getenv("KAFKA_USERNAME")
                if kafka_username:
                    config["sasl"] = {
                        "mechanism": os.getenv("KAFKA_SASL_MECHANISM", "scram-sha-512"),
                        "username": kafka_username,
                        "password": os.getenv("KAFKA_PASSWORD", "")
                    }
                return config
        elif key == config_node_constants.ARANGODB.value:
            # ArangoDB configuration fallback
            arango_url = os.getenv("ARANGO_URL")
            if arango_url:
                return {
                    "url": arango_url,
                    "username": os.getenv("ARANGO_USERNAME", "root"),
                    "password": os.getenv("ARANGO_PASSWORD"),
                    "db": os.getenv("ARANGO_DB_NAME", "es")
                }
        elif key == config_node_constants.REDIS.value:
            # Redis configuration fallback
            redis_host = os.getenv(RedisEnv.HOST)
            if redis_host:
                redis_password = os.getenv(RedisEnv.PASSWORD, "")
                return {
                    "host": redis_host,
                    "port": int(os.getenv(RedisEnv.PORT, RedisDefaults.PORT)),
                    "password": redis_password if redis_password and redis_password.strip() else None
                }
        elif key == config_node_constants.REDIS_VECTOR.value:
            # Dedicated Redis vector store config (falls back to REDIS_* env vars)
            redis_vector_host = os.getenv("REDIS_VECTOR_HOST") or os.getenv(RedisEnv.HOST)
            if redis_vector_host:
                redis_password = os.getenv("REDIS_VECTOR_PASSWORD") or os.getenv(RedisEnv.PASSWORD, "")
                return {
                    "host": redis_vector_host,
                    "port": int(os.getenv("REDIS_VECTOR_PORT", os.getenv(RedisEnv.PORT, RedisDefaults.PORT))),
                    "password": redis_password if redis_password and redis_password.strip() else None,
                    "db": 0,
                    # Dense-vector storage dtype for new indexes (FLOAT16|FLOAT32).
                    "dense_dtype": os.getenv("REDIS_VECTOR_DENSE_DTYPE", "FLOAT16"),
                }
        elif key == config_node_constants.QDRANT.value:
            # Qdrant configuration fallback
            qdrant_host = os.getenv("QDRANT_HOST")
            if qdrant_host:
                return {
                    "host": qdrant_host,
                    "port": int(os.getenv("QDRANT_PORT", "6333")),
                    "grpcPort": int(os.getenv("QDRANT_GRPC_PORT") or "6334"),
                    "apiKey": os.getenv("QDRANT_API_KEY", "qdrant"),
                }
        elif key == config_node_constants.OPENSEARCH.value:
            # OpenSearch configuration fallback
            opensearch_host = os.getenv("OPENSEARCH_HOST")
            if opensearch_host:
                return {
                    "host": opensearch_host,
                    "port": int(os.getenv("OPENSEARCH_PORT", "9200")),
                    "username": os.getenv("OPENSEARCH_USERNAME", "admin"),
                    "password": os.getenv("OPENSEARCH_PASSWORD", "admin"),
                    "useSsl": os.getenv("OPENSEARCH_USE_SSL", "false").lower() == "true",
                    "verifyCerts": os.getenv("OPENSEARCH_VERIFY_CERTS", "false").lower() == "true",
                    # HNSW / quantization tuning — all optional; defaults match OpenSearchConfig.
                    "m": int(os.getenv("OPENSEARCH_HNSW_M", "16")),
                    "efConstruction": int(os.getenv("OPENSEARCH_EF_CONSTRUCTION", "128")),
                    "efSearch": int(os.getenv("OPENSEARCH_EF_SEARCH", "100")),
                    "quantizationBits": int(os.getenv("OPENSEARCH_QUANTIZATION_BITS", "7")),
                    "confidenceInterval": float(os.getenv("OPENSEARCH_CONFIDENCE_INTERVAL", "0.99")),
                    "rrfRankConstant": int(os.getenv("OPENSEARCH_RRF_RANK_CONSTANT", "60")),
                }
        return None

    def _may_read(self, key: str) -> bool:
        """On the sandbox plane only the component's own keys (ADR-KEY-02); every key elsewhere."""
        allowed = getattr(self, "_component_keys", None)
        return allowed is None or key in allowed

    async def _migration_completed(self, key: str) -> bool:
        if not self._may_read(key):
            return False
        underlying_store = getattr(self.store, "store", self.store)
        # The deserializer parses the plain-text "true"/"false" as JSON, yielding a Python bool -- not the string.
        return await underlying_store.get_key(key) is True

    def _start_watch(self) -> None:
        """Start watching for cross-process cache invalidation.

        Backend-agnostic (R15): every ``KeyValueStore`` implements
        ``subscribe_changes()``, defaulting to a no-op for backends with no
        cross-process notification of their own. Redis uses Pub/Sub under
        the hood; etcd uses its native prefix watch; in-memory does nothing.
        This method never inspects ``self._kv_store_type`` or reaches for a
        ``store.client`` to decide what to do.
        """

        # Migration flag key (same as in Node.js kvStoreMigration.service.ts).
        # Stored as plain text ("true"/"false") by Node.js, not through
        # EncryptedKeyValueStore -- but still read through the ordinary
        # KeyValueStore.get_key() (R15, F8) rather than reaching for a
        # `.client`/`key_prefix` pair, so this never branches on
        # KV_STORE_TYPE. A no-op for etcd deployments: they never ran the
        # etcd->Redis migration, so the key is simply absent there.
        migration_flag_key = "/migrations/etcd_to_redis"

        def watch_worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._pubsub_loop = loop

            try:
                # Handles the race where migration completes before this
                # service starts and subscribes to the invalidation channel.
                try:
                    if loop.run_until_complete(self._migration_completed(migration_flag_key)):
                        self.clear_cache()
                        self._log_safe(
                            "📦 Cache cleared on startup - migration from etcd to Redis was completed"
                        )
                except Exception as e:
                    self._log_safe("Could not check migration flag: %s" % str(e), level="debug")

                # Guarded by the same lock close() uses to check/cancel the
                # subscription, so a shutdown starting during the
                # migration-flag check above is guaranteed to either see the
                # subscription here and cancel it, or be observed by the
                # _stopping recheck below -- never both missed, which would
                # leave this subscribing a client that is being closed.
                with self._pubsub_state_lock:
                    if self._stopping:
                        return
                    own_keys = getattr(self, "_component_keys", None)
                    self._change_subscription = loop.run_until_complete(
                        self.store.subscribe_changes(self._invalidation_callback)
                        if own_keys is None
                        else self.store.subscribe_changes(self._invalidation_callback, keys=own_keys)
                    )
                self._log_safe("👀 Change subscription registered for cache invalidation", level="debug")

                # Clear cache after subscription is active so any values
                # cached during the startup window are invalidated.
                self.clear_cache()
                self._log_safe("📦 Cache cleared after change subscription established", level="debug")

                # Redis's subscription is a long-running asyncio.Task that
                # must be awaited to keep processing messages. etcd's watch
                # runs on the etcd client library's own thread once
                # registered, so there is nothing further to await here.
                if isinstance(self._change_subscription, asyncio.Task):
                    loop.run_until_complete(self._change_subscription)
            except asyncio.CancelledError:
                self._log_safe("Change subscription cancelled", level="debug")
            except Exception as e:
                if not self._stopping:
                    self._log_safe("❌ Failed to set up change subscription: %s" % str(e), level="error")
            finally:
                loop.close()
                self._pubsub_loop = None

        self.watch_thread = threading.Thread(target=watch_worker, daemon=True)
        self.watch_thread.start()

    def _invalidation_callback(self, key: str) -> None:
        """Handle a cross-process change notification, from any backend.

        Special keys:
        - __CLEAR_ALL__: Clears the entire cache (used after migration)
        """
        self._change_seen_at = time.monotonic()
        try:
            if key == "__CLEAR_ALL__":
                self.clear_cache()
                self._log_safe("📦 Entire cache cleared via change notification")
            else:
                with self._cache_lock:
                    self._bump(key)
                    self.cache.pop(key, None)
                self._log_safe("📦 Cache invalidated for key: %s" % key, level="debug")
            for listener in self._change_listeners:
                listener(key)
        except Exception as e:
            self._log_safe("❌ Error in cache invalidation callback: %s" % str(e), level="error")

    def add_change_listener(self, listener: Callable[[str], None]) -> None:
        """``listener(key)`` on every cross-process change notification (``__CLEAR_ALL__`` included)."""
        self._change_listeners.append(listener)

    def remove_change_listener(self, listener: Callable[[str], None]) -> None:
        """Stop calling ``listener``; a no-op for one never added. The list is replaced, not changed in place, so a
        notification being delivered on the watch thread meanwhile finishes over the listeners it started with."""
        self._change_listeners = [added for added in self._change_listeners if added is not listener]

    def cached_at(self, key: str) -> float | None:
        """When the cached value of ``key`` was read from the store (monotonic seconds); None when none is cached."""
        with self._cache_lock:
            return self._cached_at.get(key) if key in self.cache else None

    def change_feed_seen_at(self) -> float | None:
        """When the change subscription last delivered a notification, heartbeats included (monotonic seconds);
        ``None`` when it never has: no subscription, a store that notifies no one (etcd publishes nothing of its own,
        a PostgreSQL store without a LISTEN address), or a subscription that died."""
        return getattr(self, "_change_seen_at", None)

    async def publish_change_heartbeat(self) -> None:
        """Publish a notification no value stands behind, so every subscribed process, this one included, sees its
        subscription deliver (``change_feed_seen_at``). Never raises."""
        try:
            await self.store.publish_heartbeat(CHANGE_HEARTBEAT_KEY)
        except Exception as e:
            self.logger.warning("Failed to publish the change heartbeat: %s", str(e))

    def _log_safe(self, msg: str, level: str = "info") -> None:
        """Log a message, suppressing errors from closed file handles during shutdown."""
        if self._stopping:
            return
        try:
            getattr(self.logger, level)(msg)
        except (ValueError, OSError):
            pass

    def clear_cache(self) -> None:
        """Clear the entire in-memory LRU cache.

        This should be called after migration from etcd to Redis to ensure
        all services pick up the new configuration values.
        """
        try:
            with self._cache_lock:
                self._bump(None)
                self.cache.clear()
                self._cached_at.clear()
            self._log_safe("📦 In-memory configuration cache cleared")
        except Exception as e:
            self._log_safe("❌ Failed to clear cache: %s" % str(e), level="error")

    async def set_config(
        self, key: str, value: str | int | float | bool | dict | list, *, ttl_seconds: int | None = None,
        keep_in_cache: bool = True, raise_on_error: bool = False,
    ) -> bool:
        """Set configuration value with optional encryption. ``ttl_seconds`` makes the store
        expire the key, overwritten or new (Redis ``EX``, an etcd lease). ``keep_in_cache``:
        see `get_config`.

        A failed write is False, logged once here, unless ``raise_on_error``: then the
        store's error is raised unlogged, for a caller that answers the failure itself
        (a route, so an outage answers 503). A store that answers False without
        raising is False either way."""
        try:
            self.logger.debug("set_config called for key: %s (store type: %s)", key, type(self.store).__name__)

            # Store in KV store
            try:
                expiry = {"ttl": ttl_seconds} if ttl_seconds else {}
                success = await self.store.create_key(key, value, overwrite=True, **expiry)
            except Exception as store_error:
                if raise_on_error:
                    raise
                self._log_store_failure("config.set.failed", store_error, key)
                return False

            if success:
                with self._cache_lock:
                    if keep_in_cache:
                        self._remember(key, value)
                    else:
                        self._bump(key)
                        self.cache.pop(key, None)
                self.logger.debug("Set config for key: %s, now publishing cache invalidation", key)

                # Publish cache invalidation for other processes (Redis only)
                await self._publish_cache_invalidation(key)
            else:
                self.logger.error("❌ Failed to set config for key: %s", key)

            return success

        except Exception as e:
            if raise_on_error:
                raise
            self.logger.error("❌ Failed to set config %s: %s", key, str(e))
            return False

    async def create_config_if_absent(
        self, key: str, value: str | int | float | bool | dict | list, *, ttl_seconds: int | None = None,
    ) -> bool:
        """Atomically create ``key`` only if it does not already exist.

        Returns True when this call created it, False when a value was already
        there. Unlike :meth:`set_config` this deliberately does **not** swallow
        store failures: its callers exist to tell "nobody owns this value yet"
        apart from "the store did not answer", and collapsing those two into one
        ``False`` is what makes a transient outage look like a fresh install —
        and overwrite a deployment-critical setting with a default.

        ``ttl_seconds`` makes the store expire the key (Redis ``EX``, an etcd
        lease), which is what lets it serve as a lock a crashed holder can't keep.
        """
        created = await self.store.create_key(key, value, overwrite=False, ttl=ttl_seconds)
        if created:
            with self._cache_lock:
                self._remember(key, value)
            self.logger.info("✅ Created config key %s (was absent)", key)
            await self._publish_cache_invalidation(key)
        else:
            # Someone else owns the value; drop any cached guess so the caller's
            # read-back sees theirs rather than ours.
            with self._cache_lock:
                self._bump(key)
                self.cache.pop(key, None)
            self.logger.debug("Config key %s already exists; leaving it untouched", key)
        return created

    async def compare_and_set_config(
        self, key: str, expected: str | int | float | bool | dict | list | None, new: str | int | float | bool | dict | list,  # noqa: FBT001
    ) -> bool:
        """Atomically replace ``key`` with ``new`` only if it still holds ``expected`` (None: the key is absent).

        For read-modify-write across processes: read with ``get_config(key, use_cache=False, raise_on_error=True)``,
        change it, then call this; False means another writer got there first, so read again and retry. Like
        :meth:`create_config_if_absent` a store failure raises instead of answering False, which a retry loop
        would read as "lost the race" forever.
        """
        swapped = await self.store.compare_and_set(key, expected, new)
        # Evicted either way. On a win, ``new`` is not cached: a later writer's invalidation can arrive while the
        # store call is still returning, and caching after it would serve ``new`` over that writer's value.
        # On a loss, the value is not what the caller last read, so the cached one may be stale too.
        self._evict(key)
        if swapped:
            await self._publish_cache_invalidation(key)
        return swapped

    async def update_config(self, key: str, value: str | int | float | bool | dict | list) -> bool:
        """Update configuration value with optional encryption"""
        try:
            # Check if key exists
            existing_value = await self.store.get_key(key)
            if existing_value is None:
                self.logger.warning("⚠️ Key %s does not exist, creating new key", key)
                return await self.set_config(key, value)

            # Update in KV store
            try:
                await self.store.update_value(key, value)
            except Exception as store_error:
                self._log_store_failure("config.update.failed", store_error, key)
                return False

            # Update cache with value
            with self._cache_lock:
                self._remember(key, value)
            self.logger.debug("✅ Successfully updated config for key: %s", key)

            # Publish cache invalidation for other processes (Redis only)
            await self._publish_cache_invalidation(key)
            return True

        except Exception as e:
            self.logger.error("❌ Failed to update config %s: %s", key, str(e))
            return False

    async def delete_config(self, key: str) -> bool:
        """Delete configuration value"""
        try:
            success = await self.store.delete_key(key)
            self._evict(key)  # before the publish await below, so no read in between gets the deleted value

            if success:
                self.logger.debug("✅ Successfully deleted config for key: %s", key)

                # Publish cache invalidation for other processes (Redis only)
                await self._publish_cache_invalidation(key)
            else:
                # delete_key answers False for a key that is not set; a store failure raises.
                self.logger.debug("Config key already absent: %s", key)

            return success

        except Exception as e:
            self._log_store_failure("config.delete.failed", e, key)
            return False
        finally:
            # Whatever the store answered, a copy cached here is not to be trusted: a False can follow a missed
            # invalidation, and a raise can follow a delete whose reply was lost.
            self._evict(key)

    def _evict(self, key: str) -> None:
        with self._cache_lock:
            self._bump(key)
            self.cache.pop(key, None)

    def _log_store_failure(self, event: str, error: Exception, key: str) -> None:
        """The one line for a store failure this service handles: the store and its wrappers raise without logging."""
        # Imported here: at top level it cycles (error_class -> base_client -> jwt -> this module).
        from app.utils.error_class import log_failure

        log_failure(self.logger, event, error, level=logging.ERROR, config_path=key)

    async def _publish_cache_invalidation(self, key: str) -> None:
        """Publish cache invalidation for cross-process cache sync (R15).

        Delegates unconditionally to ``store.publish_change()``: Redis
        publishes over Pub/Sub, etcd is a no-op (its own watch already
        notifies other processes), and in-memory is a no-op (single
        process). No branching on KV store type needed here.
        """
        try:
            self.logger.debug("📤 Publishing change notification for key: %s", key)
            await self.store.publish_change(key)
        except Exception as e:
            # Log but don't fail the operation - cache will eventually be consistent
            self.logger.warning("⚠️ Failed to publish cache invalidation for key %s: %s", key, str(e))

    async def close(self) -> None:
        """Shut down the configuration service and release resources."""
        if not hasattr(self, 'store') or self.store is None:
            return

        self._stopping = True

        try:
            # Cancel the change subscription if one was registered. Acquired
            # off-thread (via executor) so we don't block this event loop
            # while waiting on the watch thread's subscribe call; the lock
            # guarantees that by the time we hold it, the watch thread has
            # either registered _change_subscription (so we cancel it below)
            # or has observed _stopping and will exit without ever calling
            # the store again. Bounded: a watch thread stuck inside
            # store.subscribe_changes() holds this lock indefinitely, and
            # shutdown must not hang on it. Cancelling without the lock risks
            # racing a subscribe that is about to start, which the
            # _stopping recheck already covers.
            acquired = await asyncio.get_running_loop().run_in_executor(
                None, self._pubsub_state_lock.acquire, True, _PUBSUB_LOCK_TIMEOUT_SECONDS
            )
            if not acquired:
                self.logger.warning(
                    "Timed out waiting for the change-subscription state lock during "
                    "shutdown; cancelling the subscription without it"
                )
            try:
                handle, self._change_subscription = self._change_subscription, None
                if handle is not None:
                    if isinstance(handle, asyncio.Task) and self._pubsub_loop is not None:
                        try:
                            self._pubsub_loop.call_soon_threadsafe(handle.cancel)
                        except RuntimeError:
                            pass
                    elif not isinstance(handle, asyncio.Task):
                        # A non-Task handle (e.g. etcd's watch id) is
                        # cancelled directly through the store's own
                        # unsubscribe method rather than the event loop.
                        try:
                            await self.store.unsubscribe_changes(handle)
                        except Exception as e:
                            self.logger.warning("Failed to cancel change subscription: %s", str(e))
            finally:
                if acquired:
                    self._pubsub_state_lock.release()

            # Wait for the watch thread to finish
            if hasattr(self, 'watch_thread') and self.watch_thread.is_alive():
                self.watch_thread.join(timeout=2.0)

            await self.store.close()
            self.logger.info("✅ ConfigurationService closed successfully")
        except Exception as e:
            self.logger.warning("Error closing ConfigurationService: %s", str(e))

    async def get_redis_config(self, *, raise_on_error: bool = False) -> RedisConfig:
        """Get typed Redis connection configuration. A failed read falls back to the environment unless ``raise_on_error``."""
        raw = await self.get_config(config_node_constants.REDIS.value, raise_on_error=raise_on_error) or {}
        # A stored value of null (an install with no Redis writes its Redis entry from unset variables) reads as absent
        return RedisConfig(
            host=raw.get("host") or os.getenv(RedisEnv.HOST, RedisDefaults.HOST),
            port=int(raw.get("port") or os.getenv(RedisEnv.PORT, RedisDefaults.PORT)),
            password=raw.get("password", os.getenv(RedisEnv.PASSWORD)) or None,
            db=int(raw.get("db") or os.getenv(RedisEnv.DB, RedisDefaults.DB)),
            tls=bool(raw.get("tls", False)),
        )

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        """List all keys in a directory"""
        return await self.store.list_keys_in_directory(directory)


async def delete_config_confirmed(config_service: ConfigurationService, key: str) -> bool:
    """Delete ``key``; True when it is gone afterwards, also when it was already gone.

    ``delete_config`` answers False for a key that was not there and for a failed delete, and a
    delete retried after its answer was lost (etcd re-login) finds nothing. So a False is checked
    with a fresh read, which raises when the store can't answer.

    A function rather than a method: it works on any service with these two calls, including one
    that wraps this class.
    """
    if await config_service.delete_config(key):
        return True
    return await config_service.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True) is None


class ConfigKeyNotDeletedError(RuntimeError):
    """The store kept a key it was asked to delete."""

    # Like an outage: the same delete is worth sending again (503 + Retry-After).
    log_error_class = "unavailable"


async def delete_config_or_raise(config_service: ConfigurationService, key: str) -> None:
    """Delete ``key``, or raise when it may still be stored (an absent key counts as deleted).

    :class:`ConfigKeyNotDeletedError` when the store kept it; the read's own error when the store can't answer.
    """
    if not await delete_config_confirmed(config_service, key):
        raise ConfigKeyNotDeletedError("A stored value was not deleted")  # no key in the text: it names a user
