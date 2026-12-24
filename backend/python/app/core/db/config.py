"""Runtime configuration. Nothing here is read unless a feature builds a ``KernelDB``."""

from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import parse_qs, urlsplit, urlunsplit

from app.core.db.errors import DbConfigError

Pooler = Literal["pgbouncer_txn", "none", "azure_pgbouncer", "pgbouncer_session"]
_POOLERS = ("pgbouncer_txn", "none", "azure_pgbouncer", "pgbouncer_session")
_SERVICE = re.compile(r"[a-z][a-z0-9_]{0,30}")


_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_PLAINTEXT_MODES = ("disable", "allow", "prefer")
# Callers rebuild configs on every use; without this the same warning repeats many times per process.
_PLAINTEXT_WARNED: set[tuple[str, str, str]] = set()
_PLAINTEXT_WARNED_LOCK = threading.Lock()


def warn_if_plaintext_remote(var: str, url: str) -> None:
    """Warn once per process per (variable, host, sslmode) when a non-local PostgreSQL URL may connect without TLS.

    Names the variable, never the URL.
    """
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        query = parse_qs(parts.query)
    except ValueError:
        return
    host = (query.get("host") or [host])[0]
    if not host or host.startswith("/") or host in _LOCAL_HOSTS:
        return
    sslmode = (query.get("sslmode") or ["prefer"])[0]
    if sslmode in _PLAINTEXT_MODES:
        with _PLAINTEXT_WARNED_LOCK:
            if (var, host, sslmode) in _PLAINTEXT_WARNED:
                return
            _PLAINTEXT_WARNED.add((var, host, sslmode))
        logging.getLogger(__name__).warning(
            "%s points at a non-local PostgreSQL host without TLS; add ?sslmode=verify-full (at least require)", var
        )


# How much longer than the class's statement budget the client waits for any reply. The server ends a statement at its
# statement_timeout and answers; no reply by then plus this means the server or the path to it is gone (a connection that
# went silent). Above the in-unit raises of statement_timeout: kg samples raise query units to 10 s (kg/net.py compare,
# kg/hierarchy.py SAMPLE_WALK); a raise past the class budget plus this would be cut as a lost connection.
REPLY_SLACK_MS = 10_000


@dataclass(frozen=True, slots=True)
class TimeoutClass:
    statement_ms: int
    lock_ms: int
    work_mem_kb: int | None = None

    @property
    def reply_ms(self) -> int:
        """The longest the client waits for a reply on a connection of this class (asyncpg ``command_timeout``)."""
        return self.statement_ms + REPLY_SLACK_MS


# Defaults by service class. An org limit can lower them, never raise them.
TIMEOUT_CLASSES: dict[str, TimeoutClass] = {
    "query": TimeoutClass(5_000, 2_000),
    "api": TimeoutClass(15_000, 2_000),
    "indexing": TimeoutClass(60_000, 5_000),
    "jobs": TimeoutClass(15 * 60_000, 5_000),
}
_CLASS_OF_SERVICE = {"query": "query", "indexing": "indexing", "connectors": "indexing"}


@dataclass(frozen=True, slots=True)
class DbConfig:
    service: str  # logical service; the UoW switches to role ``pipeshub_<service>``
    dsn: str = field(repr=False)
    jobs_dsn: str = field(default="", repr=False)  # only processes that run jobs get one
    reserved_dsn: str = field(default="", repr=False)  # the reserved lane's (uow.reserved_lane); empty: ``dsn``
    pooler: Pooler = "pgbouncer_txn"
    pool_max: int = 10
    jobs_pool_max: int = 3
    # Under the 4-minute idle timeout of cloud load balancers: an idle connection above pool_min is closed after this, and one at the
    # floor is pinged before a unit uses it (pool.went_silent). 0 turns off both.
    pool_idle_seconds: float = 180.0
    pool_min: int = 1  # connections a pool keeps open when idle; 0 lets an idle process hold none
    strict: bool = True
    fence: bool = True  # write UoWs assert the deployment-profile epoch read at start
    want_extensions: tuple[str, ...] = ()
    app_version: str = "dev"

    def __post_init__(self) -> None:
        if not _SERVICE.fullmatch(self.service):
            raise DbConfigError(f"invalid service name {self.service!r}")
        if not self.dsn:
            raise DbConfigError("no database DSN configured")
        if self.pool_max < 1 or self.jobs_pool_max < 1 or self.pool_idle_seconds < 0 or self.pool_min < 0:
            raise DbConfigError("pool sizes must be at least 1, the idle time and the minimum not negative")
        if self.pooler not in _POOLERS:
            raise DbConfigError(f"pooler must be one of {_POOLERS}, got {self.pooler!r}")

    @property
    def role(self) -> str:
        return f"pipeshub_{self.service}"

    @property
    def timeout_class(self) -> str:
        return _CLASS_OF_SERVICE.get(self.service, "api")

    @property
    def statement_cache_size(self) -> int:
        # Only a direct connection may cache prepared statements. Behind any pooler the cache is off: a pooler that
        # does not track them (max_prepared_statements = 0, e.g. managed ones) breaks only under load, not at start-up.
        # Measured cost of turning the cache off: about 45% throughput (a revisit signal for psycopg 3).
        # PG_POOLER_PREPARED=1 turns it on behind a pooler that tracks them (PgBouncer 1.21+ with max_prepared_statements > 0).
        return 100 if self.pooler == "none" or os.environ.get("PG_POOLER_PREPARED", "").lower() in ("1", "true") else 0

    @classmethod
    def from_env(cls, service: str) -> DbConfig:
        env = os.environ
        for var in ("PG_CORE_URL", "PG_JOBS_URL"):
            warn_if_plaintext_remote(var, env.get(var, ""))
        return cls(
            service=service,
            dsn=env.get("PG_CORE_URL", ""),
            jobs_dsn=env.get("PG_JOBS_URL", ""),
            reserved_dsn=_with_database(env.get("PG_CORE_URL", ""), (env.get("PG_RESERVED_DATABASE") or "").strip()),
            pooler=(env.get("PG_POOLER") or "pgbouncer_txn").strip(),  # type: ignore[arg-type]
            strict=env.get("PG_STRICT", "true").strip().lower() not in ("0", "false", "no"),
            pool_max=int(env.get("PG_POOL_MAX") or 10),
            jobs_pool_max=int(env.get("PG_JOBS_POOL_MAX") or 3),
            pool_idle_seconds=float(env.get("PG_POOL_IDLE_SECONDS") or 180),
            pool_min=int(env.get("PG_POOL_MIN") or 1),
        )


def _with_database(dsn: str, database: str) -> str:
    """``dsn`` (a URL) naming ``database`` instead: the same login and server through another pooler database (alias). Empty when
    no database is named or the DSN is not a URL."""
    if not database or not dsn.startswith(("postgres://", "postgresql://")):
        return ""
    return urlunsplit(urlsplit(dsn)._replace(path="/" + database))
