# src/config/configuration_service.py
import asyncio
import contextlib
import copy
import inspect
import ipaddress
import logging
import os
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import dotenv
from cachetools import LRUCache, TTLCache
from fastapi import HTTPException

from app.config.constants.service import (
    RedisDefaults,
    RedisEnv,
    config_node_constants,
)
from app.config.key_fence import KeyFenced
from app.config.key_value_store import KeyValueStore
from app.config.replace_unreadable import current_grant
from app.config.secret_keys import (
    check_key_name,
    deletion_allowed,
    is_secret_bearing,
    org_matches,
    recovery_fields_for,
    replacement_problem,
)
from app.services.messaging.config import RedisConfig
from app.services.redis.config import key_namespace_from_env
from app.utils.encryption.component_key import (
    COMPONENT_DOCUMENTS,
    component_identity,
    process_cipher_key,
)
from app.utils.encryption.encryption_service import (
    EncryptionService,
    SecretUnavailable,
)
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
_UNREADABLE_LOG_INTERVAL_SECONDS = 60.0
# How long a remembered absent key is trusted where the cache never expires; the TTL cache (PostgreSQL) bounds it itself.
_ABSENT_MAX_AGE_SECONDS = 60.0
# The Labs settings, which the chat path reads from the cache: a save invalidates the key at once, and a cache that never
# expires (Redis, etcd) trusts a cached copy only this long, in case that notification was lost. Any org's copy of the key.
_PLATFORM_SETTINGS_KEY_SUFFIX = "/services/platform/settings"
_PLATFORM_SETTINGS_MAX_AGE_SECONDS = 60.0
_DEFAULT_KV_OPERATION_TIMEOUT_MS = 5000  # Node's DEFAULT_KV_OPERATION_TIMEOUT_MS (libs/keyValueStore/outageGuard.ts)
_KV_LIST_TIMEOUT_FACTOR = 6  # Node's KV_LIST_TIMEOUT_FACTOR: a listing walks the whole store, or a directory of it


def _kv_read_timeout_seconds() -> float:
    try:
        ms = float(os.environ.get("KV_OPERATION_TIMEOUT_MS", ""))
    except ValueError:
        ms = 0
    return (ms if ms > 0 else _DEFAULT_KV_OPERATION_TIMEOUT_MS) / 1000


async def _bounded_read(read: Awaitable[Any], deadline_factor: int = 1) -> Any:  # noqa: ANN401
    """A store read that does not answer within ``KV_OPERATION_TIMEOUT_MS`` is a ``ConnectionError`` (a paused store
    never answers), which the callers answer as ``ConfigStoreUnavailable`` (503) or as their default. Reads only: a
    write that timed out could still land, so writes keep the store's own timeouts."""
    try:
        return await asyncio.wait_for(read, _kv_read_timeout_seconds() * deadline_factor)
    except TimeoutError as e:
        raise ConnectionError("the configuration store did not answer in time") from e


class ConfigConflict(HTTPException):
    """A read-modify-write lost to a concurrent writer on every attempt. Nothing was written (409 ``CONFIG_CONFLICT``)."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(
            status_code=409,
            detail={
                "code": "CONFIG_CONFLICT",
                "message": "The configuration was changed by someone else. Nothing was changed; try again.",
            },
        )


class ConfigStoreUnavailable(ConnectionError, HTTPException):
    """The store could not be reached, for a read-modify-write or for a read that raises (503). Never a 500: the
    request may simply be retried.

    Still a ``ConnectionError``, so callers that retry, log or classify a store outage see the class they did; a route
    that lets an ``HTTPException`` through answers it as such, and the installed handler answers a route's 500 raised
    while handling one as this 503 (``app.config.secret_unavailable_handler``). The store's own error is its
    ``__cause__``. ``read=True`` is a read that writes nothing, so its detail doesn't speak of a change.
    """

    def __init__(self, key: str, *, read: bool = False) -> None:
        self.key = key
        ConnectionError.__init__(self, f"The configuration store could not be reached for {key}")
        HTTPException.__init__(
            self,
            status_code=503,
            detail=(
                "The settings store couldn't be reached. Please try again in a moment."
                if read
                else "The settings store couldn't be reached, so the change wasn't confirmed. Please try again in a moment."
            ),
            headers={"Retry-After": "5"},  # the web app asks again by itself, as for any store outage
        )

    @classmethod
    def caused_by(cls, key: str, cause: BaseException, *, read: bool = False) -> "ConfigStoreUnavailable":
        """The 503 for ``cause``, whose text stays out of the logs: a driver's message may quote what was sent
        (``error_class.mark_error(..., hide_text=True)``, set directly here because that module imports this one)."""
        with contextlib.suppress(AttributeError, TypeError):
            cause.log_hide_text = True  # type: ignore[attr-defined]
        return cls(key, read=read)


# What a read that raises answers when the settings cannot be had: never "not set".
STORE_FAILURES = (SecretUnavailable, ConfigStoreUnavailable)


def strict_secret_writes() -> bool:
    """Whether ``set_config`` refuses to overwrite a secret-bearing key.

    On unless ``CONFIG_STRICT_SECRET_WRITES`` is set to a false value (an emergency switch for an install that hits an
    overwrite the code has not been moved off yet; ``scripts/check_secret_writes.py`` keeps new ones out).
    """
    return os.getenv("CONFIG_STRICT_SECRET_WRITES", "true").lower() not in ("0", "false", "no")


class PlainWriteRefused(RuntimeError):
    """``set_config`` was asked to overwrite a secret-bearing key. Use ``update_config(key, mutate)``: it reads the stored
    value (raising when that cannot be read) and writes only if nobody changed it since."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__("A secret-bearing key cannot be overwritten with set_config; use update_config")


@dataclass(frozen=True)
class ConfigSnapshot:
    """What a read-modify-write read: a private copy of the decoded value, and the stored bytes to write against."""

    value: Any
    raw: bytes | None


# Returned by an ``update_config`` mutator to leave the stored value as it is.
NO_CHANGE = object()
_CAS_MAX_ATTEMPTS = 10
_CAS_BACKOFF_BASE_SECONDS = 0.01
_CAS_BACKOFF_CAP_SECONDS = 0.5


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

_KAFKA_CONFIG_FROM_ENV = "KAFKA_CONFIG_FROM_ENV"


def _kafka_config_from_env() -> bool:
    """Whether brokers, TLS and login come from the environment as one set, whatever is stored (the Helm chart sets this
    for an external Kafka). Only "true" says so; any other value is refused, as in the Node service."""
    value = os.getenv(_KAFKA_CONFIG_FROM_ENV) or ""
    if value not in ("", "true"):
        raise ValueError(f'{_KAFKA_CONFIG_FROM_ENV} must be "true" or unset')
    return value == "true"


class ConfigurationService:
    """Service to manage configuration using etcd or Redis store with caching."""

    def __init__(self, logger, key_value_store: KeyValueStore) -> None:
        # Every service builds this at start-up, so a namespace Redis Cluster cannot hash stops the process here, whatever store it uses.
        key_namespace_from_env()
        self.logger = logger
        self.logger.debug("Initializing ConfigurationService")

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
        self.logger.debug("Initialized EncryptionService")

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
        self._unreadable_logged: dict[str, float] = {}
        if not strict_secret_writes():
            self.logger.error(
                "CONFIG_STRICT_SECRET_WRITES is off: a secret-bearing key can be overwritten without being read. "
                "Do not run this way except to roll back."
            )
        # Bumped whenever a key's cached copy stops being trustworthy (an invalidation, a clear, a local write or
        # delete). A read keeps what it fetched only if nothing was bumped during its await: otherwise a slow read
        # that started before another process saved the key would put the old value back with a fresh timestamp.
        self._generation: dict[str, int] = {}
        self._generation_all = 0
        self.logger.debug("Initialized LRU cache with max size 1000")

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

        self.logger.debug("ConfigurationService initialized successfully")

    async def get_config(self, key: str, default: ConfigValue = None, use_cache: bool = False, *, raise_on_error: bool = False, keep_in_cache: bool = True, max_age_seconds: float | None = None) -> ConfigValue:
        """Get a configuration value (see ``_get_config_stored``); the Node-served endpoints follow ``PIPESHUB_NODE_ENDPOINT``."""
        if key == config_node_constants.KAFKA.value and _kafka_config_from_env():
            declared = self._get_env_fallback(key)
            brokers = [b for b in (declared or {}).get("brokers", []) if b]
            if not brokers:
                raise ValueError(f"{_KAFKA_CONFIG_FROM_ENV}=true needs KAFKA_BROKERS")
            return {**declared, "brokers": brokers, "bootstrap_servers": brokers}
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
        A store that can't be reached then raises `ConfigStoreUnavailable`
        (a `ConnectionError`, answered 503); any other failure is re-raised as is.

        `keep_in_cache=False` leaves the LRU alone, for keys that are many, large or
        short-lived (MCP tool catalogs) and would push org config out of it.

        `max_age_seconds` bounds how stale a cache hit may be: an older entry is
        read from the store again. Invalidations still drop entries at once; the
        bound covers the case where the subscription that delivers them died, for
        a key that is acted on (the artifact flags).
        """
        check_key_name(key)
        if max_age_seconds is None and key.endswith(_PLATFORM_SETTINGS_KEY_SUFFIX):
            max_age_seconds = _PLATFORM_SETTINGS_MAX_AGE_SECONDS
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
                        cached = self.cache[key]
                        if cached is not None and cached != {}:
                            # Not the key: cached entries hold credentials, and nothing derived
                            # from them belongs in a log line.
                            self.logger.debug("Config cache hit")
                            return cached
                        # A remembered absence, or an empty entry still to be filled. A cache that never expires (Redis,
                        # etcd) trusts either only so long, in case the change notification for a write was lost.
                        if isinstance(self.cache, TTLCache) or (
                            time.monotonic() - self._cached_at.get(key, float("-inf")) <= _ABSENT_MAX_AGE_SECONDS
                        ):
                            return default if cached is None else cached

            # Only passed when set, so the default call is unchanged for every
            # store and test double; the encrypted stores swallow a failed read
            # into None unless asked, which reads here as a missing key. A cached
            # read always asks: the absence it remembers must be a key no one set,
            # never a read that failed.
            if raise_on_error or use_cache:
                value = await _bounded_read(self.store.get_key(key, raise_on_error=True))
            else:
                value = await _bounded_read(self.store.get_key(key))
            if value is None:
                # Try environment variable fallback for specific services
                env_fallback = self._get_env_fallback(key)
                # No key in these two lines either, for the same reason as the
                # cache hit above.
                if env_fallback is not None:
                    self.logger.debug("Using environment variable fallback for a config key")
                    with self._cache_lock:
                        self._remember_unless_changed(key, env_fallback, read_from, read_started)
                    return env_fallback

                self.logger.debug("Config cache miss")
                # Remembered like a value, so a key no one set (an org's own copy of a setting it inherits) is not a
                # store read on every cached lookup; a write's invalidation drops it the same way.
                # Only after a read that would have raised: an encrypted store answers None for a failed plain read.
                if keep_in_cache and (raise_on_error or use_cache):
                    with self._cache_lock:
                        self._remember_unless_changed(key, None, read_from, read_started)
                return default
            if keep_in_cache:
                with self._cache_lock:
                    self._remember_unless_changed(key, value, read_from, read_started)
            return value
        except SecretUnavailable as e:
            # Stored but unreadable: never the default, the env fallback or None.
            self._warn_unreadable(key, e)
            raise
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
                if isinstance(e, ConnectionError) and not isinstance(e, ConfigStoreUnavailable):
                    raise ConfigStoreUnavailable.caused_by(key, e, read=True) from e
                raise
            # Try environment variable fallback on error
            env_fallback = self._get_env_fallback(key)
            if env_fallback is not None:
                # The error line above already names the key.
                self.logger.debug("Using environment variable fallback after the error")
                return env_fallback
            return default

    async def get_config_for_save(self, key: str, default: Any = None) -> Any:  # noqa: ANN401
        """Read ``key`` for a save route that merges the stored value into a new one (uncached, raising when unreadable).

        An unreadable value raises ``SecretUnavailable`` (503), exactly as ``get_config`` does, except under an explicit
        replacement (``replaceUnreadable``: the request's grant, see ``app.config.replace_unreadable``) of a key whose
        secret fields ``RECOVERY_SECRET_FIELDS`` lists: the stored value is then taken as absent, so the route builds the
        whole new value from the request alone. The write itself still goes through ``update_config``, which checks that
        every secret field is fresh and writes once against the unreadable bytes.
        """
        try:
            return await self.get_config(key, default=default, use_cache=False, raise_on_error=True)
        except SecretUnavailable:
            grant = current_grant()
            if grant is None or recovery_fields_for(key) is None or not org_matches(key, grant.org_id):
                raise
            return default

    def _warn_unreadable(self, key: str, error: SecretUnavailable) -> None:
        """One WARNING per key per interval, without a traceback: an unreadable key is read on every request."""
        now = time.monotonic()
        with self._cache_lock:
            last = self._unreadable_logged.get(key)
            if last is not None and now - last < _UNREADABLE_LOG_INTERVAL_SECONDS:
                return
            self._unreadable_logged[key] = now
        self.logger.warning("Stored configuration cannot be read (key=%s, reason=%s)", key, error.reason)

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
                # "host", "host:port", "[fd00::1]:port" or a bare IPv6 address.
                first = brokers_list[0]
                host, port = first, ""
                if first.startswith("["):
                    host, _, rest = first[1:].partition("]")
                    port = rest.removeprefix(":")
                elif first.count(":") == 1:
                    host, _, port = first.partition(":")
                config = {
                    "host": host,
                    "port": int(port or 9092),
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
                    # Needed for managed Qdrant Cloud (TLS on 6333/6334).
                    "https": os.getenv("QDRANT_HTTPS", "false").lower() == "true",
                    "prefer_grpc": os.getenv("QDRANT_PREFER_GRPC", "true").lower() == "true",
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
                    # Empty is "not said", which OpenSearchConfig decides from the security profile.
                    "verifyCerts": (os.getenv("OPENSEARCH_VERIFY_CERTS") or "").strip().lower() == "true"
                    if (os.getenv("OPENSEARCH_VERIFY_CERTS") or "").strip() else None,
                    "caCerts": os.getenv("OPENSEARCH_CA_CERTS") or None,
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
        check_key_name(key)
        if ttl_seconds is not None and ttl_seconds <= 0:
            # 0 used to read as "no TTL", which made a lease write create-only on a secret-bearing key.
            raise ValueError(f"ttl_seconds must be positive or None, not {ttl_seconds}")
        try:
            self.logger.debug("set_config called for key: %s (store type: %s)", key, type(self.store).__name__)

            # A key the store encrypts can be created here but never replaced: replacing it blind is how an
            # unreadable value used to be overwritten. A TTL marks a lease or a cache entry, which holds no secret to lose.
            create_only = strict_secret_writes() and is_secret_bearing(key) and not ttl_seconds
            if not strict_secret_writes() and is_secret_bearing(key) and not ttl_seconds:
                self.logger.error(
                    "CONFIG_STRICT_SECRET_WRITES is off: set_config is overwriting a secret-bearing key "
                    "(%s) that update_config would have protected. Roll-back switch only.", key,
                )
            try:
                expiry = {"ttl": ttl_seconds} if ttl_seconds else {}
                success = await self.store.create_key(key, value, overwrite=not create_only, **expiry)
                if create_only and not success and isinstance(await self.store.get_raw(key), (bytes, bytearray)):
                    raise PlainWriteRefused(key)
            except (PlainWriteRefused, KeyFenced):
                raise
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
                self.logger.error("Failed to set config for key: %s", key)

            return success

        except (PlainWriteRefused, KeyFenced):
            raise
        except Exception as e:
            if raise_on_error:
                raise
            self.logger.error("Failed to set config %s: %s", key, str(e))
            return False

    async def create_config_if_absent(
        self, key: str, value: str | int | float | bool | dict | list, *, ttl_seconds: int | None = None,
        keep_in_cache: bool = True,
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
        ``keep_in_cache``: see `get_config`.
        """
        check_key_name(key)
        created = await self.store.create_key(key, value, overwrite=False, ttl=ttl_seconds)
        if created:
            with self._cache_lock:
                if keep_in_cache:
                    self._remember(key, value)
                else:
                    self._bump(key)
                    self.cache.pop(key, None)
            self.logger.info("Created config key %s (was absent)", key)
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
        change it, then call this; False means another writer got there first, so read again and retry. Compared on the
        decoded value, and written only if the stored bytes are still the ones that value was read from. A stored value
        that cannot be read raises ``SecretUnavailable`` (it is never compared as absent), and a store failure raises
        ``ConfigStoreUnavailable`` instead of answering False, which a retry loop would read as "lost the race" forever.
        """
        snapshot = await self.read_config_for_update(key)
        if snapshot.value != expected:
            self._evict(key)
            return False
        try:
            # Not cached on a win: a later writer's invalidation can arrive while the store call is still returning.
            await self.write_config_if_unchanged(key, snapshot, new, keep_in_cache=False)
        except ConfigConflict:
            self._evict(key)
            return False
        return True

    async def read_config_for_update(self, key: str, default: Any = None) -> ConfigSnapshot:  # noqa: ANN401
        """Read ``key`` for a read-modify-write: uncached, with the bytes :meth:`write_config_if_unchanged` checks.

        ``default`` stands in when nothing is stored. A stored value that cannot be read raises
        ``SecretUnavailable``, whatever ``default`` is, so the caller never writes over it.
        """
        check_key_name(key)
        try:
            value, raw = await self.store.get_for_update(key)
        except SecretUnavailable as e:
            self._warn_unreadable(key, e)
            raise
        except ConfigStoreUnavailable:
            raise
        except ConnectionError as e:
            raise ConfigStoreUnavailable.caused_by(key, e) from e
        return ConfigSnapshot(copy.deepcopy(default if value is None else value), raw)

    async def _read_once(self, key: str, default: Any) -> tuple[ConfigSnapshot, SecretUnavailable | None]:  # noqa: ANN401
        """One uncached read of the stored bytes, decoded here. When they cannot be read the snapshot holds exactly those
        bytes (no second read), so an explicit replacement or deletion swaps against the bytes that failed: a value
        saved after them, by this process or by one holding another key, makes the swap a conflict."""
        try:
            raw = await _bounded_read(self.store.get_raw(key))
        except ConnectionError as e:
            raise ConfigStoreUnavailable.caused_by(key, e) from e
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            return ConfigSnapshot(copy.deepcopy(default), raw), None
        try:
            value = self.store.decode_raw(key, bytes(raw))
        except NotImplementedError:
            # A backend used without the encrypted wrapper (tests, tools) has no decoder of its own; it never decrypts,
            # so its own read-for-update is enough.
            try:
                value, raw = await _bounded_read(self.store.get_for_update(key))
            except ConnectionError as e:
                raise ConfigStoreUnavailable.caused_by(key, e) from e
        except SecretUnavailable as unreadable:
            self._warn_unreadable(key, unreadable)
            return ConfigSnapshot(None, bytes(raw)), unreadable
        return ConfigSnapshot(copy.deepcopy(default if value is None else value), raw), None

    async def write_config_if_unchanged(
        self, key: str, snapshot: ConfigSnapshot, value: Any, *, keep_in_cache: bool = True  # noqa: ANN401
    ) -> None:
        """Write ``value`` only if ``key`` still holds the bytes ``snapshot`` read; otherwise raise ``ConfigConflict``.

        A store that can't be reached raises ``ConfigStoreUnavailable`` (503), so an outage is never reported as a
        conflict or as a server bug (500).
        """
        try:
            saved = await self.store.compare_and_set(key, snapshot.raw, value)
        except ConfigStoreUnavailable:
            raise
        except ConnectionError as e:
            raise ConfigStoreUnavailable.caused_by(key, e) from e
        if not saved:
            raise ConfigConflict(key)
        with self._cache_lock:
            if keep_in_cache:
                self._remember(key, value)
            else:
                self._bump(key)
                self.cache.pop(key, None)
        await self._publish_cache_invalidation(key)

    async def delete_config_if_unchanged(self, key: str, snapshot: ConfigSnapshot) -> None:
        """Delete ``key`` only if it still holds the bytes ``snapshot`` read (:meth:`read_config_for_update`); otherwise
        raise ``ConfigConflict``, having deleted nothing. A snapshot of an absent key deletes nothing: a value stored
        since was never read. A store that can't be reached raises ``ConfigStoreUnavailable`` (503)."""
        check_key_name(key)
        if not snapshot.raw:
            return
        try:
            deleted = await self.store.compare_and_delete(key, bytes(snapshot.raw))
        except ConfigStoreUnavailable:
            raise
        except ConnectionError as e:
            raise ConfigStoreUnavailable.caused_by(key, e) from e
        self._evict(key)
        if not deleted:
            raise ConfigConflict(key)
        await self._publish_cache_invalidation(key)

    async def update_config(
        self,
        key: str,
        mutate: Callable[[Any], Any],
        *,
        default: Any = None,  # noqa: ANN401
        max_attempts: int = _CAS_MAX_ATTEMPTS,
        keep_in_cache: bool = True,
    ) -> bool:
        """Read-modify-write of a secret-bearing key that cannot overwrite what it did not read.

        Reads the stored bytes uncached, hands ``mutate`` a copy of the decoded value (``default`` when
        nothing is stored), and writes the result only if the bytes are still the ones it read. On a
        lost race it reads again, up to ``max_attempts``, then raises ``ConfigConflict``. A stored value
        that cannot be read raises ``SecretUnavailable`` and nothing is written. ``mutate`` returns the
        new value, or ``NO_CHANGE``; it may be async. Returns ``True`` once the key holds the result (or needed no change). A
        store that can't be reached raises ``ConfigStoreUnavailable`` (503).
        """
        check_key_name(key)
        for attempt in range(max_attempts):
            snapshot, unreadable = await self._read_once(key, default)
            if unreadable is not None:
                snapshot = self._snapshot_for_replacement(key, default, snapshot, unreadable)
            updated = mutate(copy.deepcopy(snapshot.value))
            if inspect.isawaitable(updated):
                updated = await updated
            if updated is NO_CHANGE:
                if unreadable is not None:
                    raise unreadable
                return True
            if unreadable is not None:
                await self._replace_unreadable(key, snapshot, updated, unreadable, keep_in_cache)
                return True
            try:
                await self.write_config_if_unchanged(key, snapshot, updated, keep_in_cache=keep_in_cache)
            except ConfigConflict:
                # Full-jitter exponential backoff: losers of one race spread out instead of colliding again in step.
                await asyncio.sleep(random.uniform(0, min(_CAS_BACKOFF_CAP_SECONDS, _CAS_BACKOFF_BASE_SECONDS * 2**attempt)))
                continue
            return True
        raise ConfigConflict(key)

    def _snapshot_for_replacement(
        self, key: str, default: Any, failed: ConfigSnapshot, unreadable: SecretUnavailable  # noqa: ANN401
    ) -> ConfigSnapshot:
        """The unreadable bytes to replace, or the original ``SecretUnavailable`` when no explicit replacement is allowed.

        Needs a ``ReplaceUnreadableGrant`` for this request (see ``app.config.replace_unreadable``) and a key that lists
        its secret fields. The mutator then starts from ``default``, never from the unreadable value.
        """
        grant = current_grant()
        if grant is None or recovery_fields_for(key) is None:
            raise unreadable
        if not org_matches(key, grant.org_id):
            self.logger.warning("Replacement of an unreadable stored value refused (key=%s): another organisation's key", key)
            raise unreadable
        return ConfigSnapshot(copy.deepcopy(default), failed.raw)

    async def _replace_unreadable(
        self, key: str, snapshot: ConfigSnapshot, value: Any, unreadable: SecretUnavailable, keep_in_cache: bool  # noqa: ANN401
    ) -> None:
        """Write the replacement once, against the unreadable bytes; audit it. Refused values leave the key untouched."""
        grant = current_grant()
        problem = replacement_problem(key, value)
        if grant is not None and problem is None and not org_matches(key, grant.org_id):
            problem = "the key belongs to another organisation"
        if grant is None or problem is not None:
            self.logger.warning("Replacement of an unreadable stored value refused (key=%s): %s", key, problem)
            raise unreadable
        # One attempt: a concurrent change is a 409, never retried into an overwrite.
        await self.write_config_if_unchanged(key, snapshot, value, keep_in_cache=keep_in_cache)
        self.logger.warning(
            "audit: unreadable stored configuration replaced (key=%s, org=%s, user=%s, reason=%s)",
            key, grant.org_id, grant.user_id, grant.reason,
            extra={"audit": True, "event": "config.replace_unreadable", "key": key, "org_id": grant.org_id,
                   "user_id": grant.user_id, "reason": grant.reason},
        )

    async def delete_unreadable_config(
        self, key: str, *, impact: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    ) -> bool:
        """Delete ``key`` only while its stored value cannot be read, as an explicit, audited admin action.

        For a per-instance record with no replace path (``deletion_allowed``). ``False`` when nothing is stored or the
        value reads (the caller deletes a readable record its usual way). An unreadable value is deleted only under this
        request's ``ReplaceUnreadableGrant`` (otherwise its ``SecretUnavailable`` is raised, 503), and once, by a
        compare-and-delete against the unreadable bytes: a concurrent change is a 409 ``ConfigConflict``.

        ``impact``, when given, is awaited once the record is known to be unreadable and before it is deleted; what it
        returns (never a stored value) goes into the audit event. If it raises, nothing is deleted.
        """
        check_key_name(key)
        failed, unreadable = await self._read_once(key, None)
        if unreadable is not None:
            grant = current_grant()
            if grant is None or not deletion_allowed(key):
                raise unreadable
            if not org_matches(key, grant.org_id):
                self.logger.warning("Deletion of an unreadable stored value refused (key=%s): another organisation's key", key)
                raise unreadable
            raw = failed.raw
            detail = await impact() if impact is not None else {}
            if not await self.store.compare_and_delete(key, raw):
                raise ConfigConflict(key) from unreadable
            with self._cache_lock:
                self.cache.pop(key, None)
            await self._publish_cache_invalidation(key)
            self.logger.warning(
                "audit: unreadable stored configuration deleted (key=%s, org=%s, user=%s, reason=%s, impact=%s)",
                key, grant.org_id, grant.user_id, unreadable.reason, detail,
                extra={**detail, "audit": True, "event": "config.delete_unreadable", "key": key,
                       "org_id": grant.org_id, "user_id": grant.user_id, "reason": unreadable.reason},
            )
            return True
        return False

    async def delete_config(self, key: str) -> bool:
        """Delete configuration value"""
        check_key_name(key)
        try:
            success = await self.store.delete_key(key)
            self._evict(key)  # before the publish await below, so no read in between gets the deleted value

            if success:
                self.logger.debug("Successfully deleted config for key: %s", key)

                # Publish cache invalidation for other processes (Redis only)
                await self._publish_cache_invalidation(key)
            else:
                # delete_key answers False for a key that is not set; a store failure raises.
                self.logger.debug("Config key already absent: %s", key)

            return success

        except KeyFenced:
            raise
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
            self.logger.debug("Publishing change notification for key: %s", key)
            await self.store.publish_change(key)
        except Exception as e:
            # Log but don't fail the operation - cache will eventually be consistent
            self.logger.warning("Failed to publish cache invalidation for key %s: %s", key, str(e))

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
            self.logger.info("ConfigurationService closed successfully")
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
        """List all keys in a directory. A store that can't be reached, or doesn't finish within the listing deadline,
        raises ``ConfigStoreUnavailable`` (503): never an empty or partial list."""
        try:
            return await _bounded_read(self.store.list_keys_in_directory(directory), _KV_LIST_TIMEOUT_FACTOR)
        except ConnectionError as e:
            raise ConfigStoreUnavailable.caused_by(directory, e, read=True) from e


async def update_config_changed(
    config_service: ConfigurationService, key: str, mutate: Callable[[Any], Any], **kwargs: Any,  # noqa: ANN401
) -> bool:
    """``update_config``, answering whether a value was written. ``update_config`` answers True when ``mutate`` returned
    ``NO_CHANGE`` too ("the key needed no change"); a caller that logs or acts on "stored" needs to tell the two apart: a
    mutator that answers ``NO_CHANGE`` means the value is no longer the one the change assumed (a lost race). The answer
    is about the last time ``mutate`` ran, which is the one whose result was written (or not)."""
    changed = False

    def wrapped(current: Any) -> Any:  # noqa: ANN401
        nonlocal changed
        result = mutate(current)
        if inspect.isawaitable(result):
            async def settle() -> Any:  # noqa: ANN401
                nonlocal changed
                settled = await result
                changed = settled is not NO_CHANGE
                return settled

            return settle()
        changed = result is not NO_CHANGE
        return result

    written = await config_service.update_config(key, wrapped, **kwargs)
    return changed and written is not False


def start_over_unless_readable(key: str, value: Any) -> Callable[[Any], Any]:  # noqa: ANN401
    """The ``update_config`` mutator of an explicit replacement that starts a list over: ``value`` goes over the
    unreadable list (handed in as the empty default) or an absent one, and a list that reads now (another admin replaced
    it meanwhile) is a ``ConfigConflict`` (409), so that replacement is never wiped."""
    def start_over(current: Any) -> Any:  # noqa: ANN401
        if current:
            raise ConfigConflict(key)
        return value

    return start_over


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
