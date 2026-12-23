"""Configuration types for :mod:`app.services.redis`.

Kept free of any ``redis`` import so it can be constructed by callers that
never touch a client directly (e.g. ``ConfigurationService`` bootstrap code).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Literal, Optional
from urllib.parse import unquote, urlsplit

ScaleReads = Literal["master", "slave", "all"]

# redis-py 6+ defaults to RESP3, which turns FT.* / XREAD replies into maps.
# The vector store, streams and Lua helpers parse the RESP2 array shapes.
# One exception: the vector store's search legs use a client of their own with
# ``ClientOptions(protocol=3)``, because RediSearch says that a query ran out of
# time (and answered with part of its matches) only in a RESP3 reply's warning.
RESP_PROTOCOL = 2

# The spellings operators actually write. Matching only "true" meant
# `REDIS_TLS_ENABLED=1` produced a *plaintext* connection still carrying the
# Redis password, and -- worse, because it defaults on --
# `REDIS_TLS_REJECT_UNAUTHORIZED=yes` silently *disabled* certificate
# verification. Both fail open with no error to notice.
_TRUTHY = frozenset({"true", "1", "yes", "on"})
_FALSY = frozenset({"false", "0", "no", "off"})


def key_namespace_from_env(name: str = "REDIS_KEY_NAMESPACE") -> str:
    """The key namespace from the environment, or ``""`` when unset.

    A namespace with ``{`` or ``}`` in it is refused. The keys that must land in one Redis Cluster slot name their hash tag with
    braces, and Redis hashes the text between the *first* ``{`` and the next ``}``: a brace in the namespace moves that tag, so
    the keys of one record fall in different slots, the multi-key scripts that touch them fail with CROSSSLOT, and a crash charge
    that fails there is lost. Standalone Redis would work, then break on the move to a cluster, so it is refused everywhere,
    at start-up, not left to the first charge.
    """
    namespace = os.getenv(name, "") or ""
    if "{" in namespace or "}" in namespace:
        raise ValueError(
            f"{name}={namespace!r} contains a curly brace. Redis Cluster reads the text between the first '{{' and the next '}}' "
            "of a key as its hash tag, so a brace in the namespace moves the tag of every key that must share a slot "
            "(CROSSSLOT). Use a namespace without '{' or '}'."
        )
    return namespace


def _env_flag(name: str, default: bool) -> bool:  # noqa: FBT001
    """Raise on an unrecognized non-empty value rather than falling back.

    These two settings decide whether a credential-bearing Redis connection is
    encrypted and whether its certificate is checked, and a typo has no safe
    reading: ``REDIS_TLS_ENABLED=ture`` would silently mean plaintext, and
    ``REDIS_TLS_REJECT_UNAUTHORIZED=yse`` would silently mean unverified.
    Refusing to start beats guessing either one.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized == "":
        return default
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    raise ValueError(
        f"{name}={raw!r} is not a valid boolean. Use one of "
        f"{'/'.join(sorted(_TRUTHY))} or {'/'.join(sorted(_FALSY))}. Refusing "
        "to guess: this setting controls whether the Redis connection is "
        "encrypted and verified."
    )



@dataclass
class Credentials:
    """Rotating credentials returned by ``RedisConnectionConfig.credentials_provider``."""

    username: Optional[str]
    password: str


@dataclass
class ClientOptions:
    """Portable client knobs; each provider maps these onto its own client (R12).

    ``blocking=True`` is for dedicated connections used for ``XREADGROUP
    BLOCK``, ``SUBSCRIBE``, or any other long-lived call that must not be
    reclaimed by a bounded pool -- standalone honours it by disabling the
    pool's blocking wait; cluster/extension providers honour it however their
    client library requires (e.g. a dedicated node connection).
    """

    decode_responses: bool = True
    # The pool size when ``blocking=True``; any other standalone client gets
    # redis-py's default size (100). Both queue when full rather than raise. A
    # consumer that parks one connection in ``XREADGROUP BLOCK`` while acking
    # and claiming on the same client needs headroom here.
    max_connections: int = 10
    socket_timeout_seconds: float = 5.0
    socket_connect_timeout_seconds: float = 5.0
    health_check_interval_seconds: int = 30
    retry_attempts: int = 3
    blocking: bool = False
    # How long a command waits for a free connection when the client's pool is
    # full, before the pool raises (every standalone client queues, see
    # ``StandaloneRedisProvider``).
    pool_timeout_seconds: float = 5.0
    # The wire protocol; None is RESP_PROTOCOL. Only a client whose replies need what RESP2 drops asks for 3: RediSearch reports a
    # query that ran out of time, and answered with part of its matches, only in a RESP3 reply's ``warning``.
    protocol: int | None = None


@dataclass
class RedisConnectionConfig:
    """Everything a connection provider needs to build clients.

    ``db`` is DEPRECATED (R4): honoured only by ``StandaloneRedisProvider``.
    The factory rejects ``db != 0`` when the selected mode is not
    ``standalone`` so an upgrade never silently falls back to an empty
    database. New deployments should isolate environments via ``key_namespace``
    instead, which is applied inside explicit key builders (R9) -- never as
    a client-level prefix.
    """

    host: str = "localhost"
    port: int = 6379
    username: Optional[str] = None
    password: Optional[str] = None
    # Rotating credentials (e.g. MemoryDB IAM auth); takes precedence over
    # username/password when set (R21). Signature intentionally stable so an
    # extension provider never needs an interface change to support IAM rotation.
    credentials_provider: Optional[Callable[[], Awaitable[Credentials]]] = None
    tls: bool = False
    tls_reject_unauthorized: bool = True
    tls_ca_path: Optional[str] = None
    db: int = 0
    key_namespace: str = ""
    connect_timeout_seconds: float = 10.0
    # Cluster-specific; ignored by StandaloneRedisProvider (R21).
    cluster_endpoints: list[str] = field(default_factory=list)
    scale_reads: ScaleReads = "master"
    nat_map: dict[str, tuple[str, int]] = field(default_factory=dict)

    @staticmethod
    def from_host_port(
        host: str,
        port: int,
        password: Optional[str] = None,
        db: int = 0,
        username: Optional[str] = None,
        tls: bool = False,
    ) -> "RedisConnectionConfig":
        """Adapt the legacy ``host``/``port``/``password``/``db`` shape used
        throughout the messaging and config-store modules (e.g.
        ``app.services.messaging.config.RedisConfig``,
        ``ConfigurationService.get_redis_config()``) into a full connection
        config. Process-wide settings that shape predates -- cluster
        endpoints, key namespace, TLS trust material -- are layered on top
        from the environment, since every one of those call sites talks to
        the same Redis deployment as everything else in the process.

        ``tls`` is OR-ed with ``REDIS_TLS_ENABLED`` rather than replacing it:
        an install that enabled TLS through the admin UI has the flag only in
        its stored config and no env var set, so ignoring it here would
        downgrade that deployment to plaintext.
        """
        base = RedisConnectionConfig.from_env()
        base.host = host
        base.port = port
        base.password = password
        base.db = db
        # Only override the env-derived username when a caller actually
        # supplies one. The stored Redis config has no username field at all,
        # so `REDIS_USERNAME` is the only source there is -- assigning the
        # parameter unconditionally nulled it at every call site, which breaks
        # any Redis ACL deployment that has disabled the default user.
        if username is not None:
            base.username = username
        base.tls = base.tls or bool(tls)
        # A sandbox-plane component logs in as its own ACL user, whatever login the stored config names (SEC-D-03).
        from app.utils.encryption.component_key import component_redis_login

        login = component_redis_login()
        if login is not None:
            base.username, base.password = login
        return base

    @staticmethod
    def from_redis_config(config: object) -> "RedisConnectionConfig":
        """Adapt a stored Redis config object (``app.services.messaging.config``
        ``RedisConfig`` / ``RedisStreamsConfig``, or the typed config
        ``ConfigurationService.get_redis_config()`` returns) in one call.

        Preferred over calling ``from_host_port`` field-by-field: every call
        site that spelled the fields out by hand dropped ``tls``, silently
        downgrading a TLS-configured deployment to a plaintext connection.
        Adding a field to the stored model now reaches every caller.
        """
        return RedisConnectionConfig.from_host_port(
            host=getattr(config, "host", "localhost"),
            port=getattr(config, "port", 6379),
            password=getattr(config, "password", None),
            db=getattr(config, "db", 0),
            username=getattr(config, "username", None),
            tls=bool(getattr(config, "tls", False)),
        )

    @staticmethod
    def for_cache(config: object) -> "RedisConnectionConfig":
        """The Redis that holds caches: ``REDIS_CACHE_URL`` when set, else the
        main Redis (``from_redis_config``), so a single-Redis install is unchanged.

        Only rebuildable entries go here (a lost key is a miss), so the cache
        instance may run an evicting ``maxmemory-policy`` while the main one,
        which holds the key-value store, broker streams, leases and counters,
        stays on ``noeviction``. TLS comes from the scheme (``rediss://``);
        the CA path, verification, timeout and key namespace from ``REDIS_*``.
        The mode is ``REDIS_MODE``: on cluster the URL's host is the seed node.
        """
        url = os.getenv("REDIS_CACHE_URL", "").strip()
        if not url:
            return RedisConnectionConfig.from_redis_config(config)
        parts = urlsplit(url)
        err = (
            "REDIS_CACHE_URL must look like redis://[user:password@]host[:port][/db] "
            "(rediss:// for TLS)"
        )
        try:
            port = parts.port or 6379
        except ValueError as exc:
            raise ValueError(err) from exc
        path = parts.path.strip("/")
        if parts.scheme not in ("redis", "rediss") or not parts.hostname or not (path == "" or path.isdigit()):
            raise ValueError(err)
        base = RedisConnectionConfig.from_env()
        base.host = parts.hostname
        base.port = port
        # The cache is another server: credentials come from the URL only, never REDIS_USERNAME/PASSWORD.
        base.username = unquote(parts.username) if parts.username else None
        base.password = unquote(parts.password) if parts.password else None
        base.db = int(path or "0")
        base.tls = parts.scheme == "rediss"
        base.cluster_endpoints = []
        return base

    @staticmethod
    def from_env(prefix: str = "REDIS_") -> "RedisConnectionConfig":
        """Build config from the standard ``REDIS_*`` environment variables."""
        endpoints_raw = os.getenv(f"{prefix}CLUSTER_ENDPOINTS", "")
        endpoints = [e.strip() for e in endpoints_raw.split(",") if e.strip()]
        nat_map = _parse_nat_map(os.getenv(f"{prefix}CLUSTER_NAT_MAP", ""))
        return RedisConnectionConfig(
            host=os.getenv(f"{prefix}HOST", "localhost"),
            port=int(os.getenv(f"{prefix}PORT", "6379")),
            username=os.getenv(f"{prefix}USERNAME") or None,
            password=os.getenv(f"{prefix}PASSWORD") or None,
            tls=_env_flag(f"{prefix}TLS_ENABLED", False),
            tls_reject_unauthorized=_env_flag(
                f"{prefix}TLS_REJECT_UNAUTHORIZED", True
            ),
            tls_ca_path=os.getenv(f"{prefix}TLS_CA_PATH") or None,
            db=int(os.getenv(f"{prefix}DB", "0")),
            key_namespace=key_namespace_from_env(f"{prefix}KEY_NAMESPACE"),
            connect_timeout_seconds=float(os.getenv(f"{prefix}TIMEOUT", "10000")) / 1000,
            cluster_endpoints=endpoints,
            scale_reads=os.getenv(f"{prefix}CLUSTER_SCALE_READS", "master"),  # type: ignore[arg-type]
            nat_map=nat_map,
        )


def _parse_nat_map(raw: str) -> dict[str, tuple[str, int]]:
    """Parse ``internalHost:internalPort=externalHost:externalPort,...`` (R3, F3).

    Kubernetes-fronted self-hosted clusters advertise pod-internal
    ``CLUSTER SLOTS``/``CLUSTER SHARDS`` addresses that are unreachable from
    outside the cluster network; MemoryDB's private-VPC addressing has the
    same shape. Both need the client to remap the address it discovers to
    one it can actually dial, which is why this lives in the shared config
    rather than being MemoryDB-specific.
    """
    nat_map: dict[str, tuple[str, int]] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        internal, _, external = entry.partition("=")
        if not external:
            raise ValueError(
                f"Invalid REDIS_CLUSTER_NAT_MAP entry {entry!r}; expected "
                "'internalHost:internalPort=externalHost:externalPort'."
            )
        err_msg = (
            f"Invalid REDIS_CLUSTER_NAT_MAP entry {entry!r}; expected "
            "'internalHost:internalPort=externalHost:externalPort'."
        )

        int_host, _, int_port_str = internal.strip().rpartition(":")
        if not int_host or not int_port_str.isdigit():
            raise ValueError(err_msg)
        int_port = int(int_port_str)
        if int_port < 1 or int_port > 65535:
            raise ValueError(err_msg)

        ext_host, _, ext_port_str = external.rpartition(":")
        if not ext_host or not ext_port_str.isdigit():
            raise ValueError(err_msg)
        ext_port = int(ext_port_str)
        if ext_port < 1 or ext_port > 65535:
            raise ValueError(err_msg)

        nat_map[internal.strip()] = (ext_host, ext_port)
    return nat_map
