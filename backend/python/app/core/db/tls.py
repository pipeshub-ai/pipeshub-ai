"""Whether a PostgreSQL URL may connect to a non-local server without TLS, as libpq and asyncpg read it, and the one warning for it.

Standard library only: the migration image (``backend/db/Dockerfile``) copies this file and ``db`` loads it by path, so the runtime,
``db.migrate`` and ``db.bootstrap_roles`` share one classifier and one text. The Node runtime has its own (``libs/db/pool.ts``),
because node-pg reads ``sslmode`` differently.

* Each URL is read as the driver that uses it reads it: asyncpg for the services, libpq for the db tools (``driver="libpq"``).
  That decides the host (authority, ``?host=``, ``PGHOST``; every host of a list must be local) and the sslmode.
* No ``sslmode`` in the URL means ``PGSSLMODE``, and without that ``prefer``, which falls back to plaintext. ``allow`` and
  ``prefer`` may connect without TLS, so they warn.
* A URL whose target this module cannot work out with certainty (a service file, ``hostaddr``, an encoded separator, a parse
  it cannot follow) is ``unknown`` and warns, because this is a warning and must fail toward warning. An explicit
  ``sslmode=require``/``verify-ca``/``verify-full`` (TLS) or ``disable`` in the URL or ``PGSSLMODE`` always decides first.
* An explicit ``sslmode=disable`` is the URL's own choice: it is logged once at info, never as a warning.
* ``PG_ALLOW_PLAINTEXT=1`` allows plaintext for every URL of the process, which is logged once.

A later release refuses what warns today, unless one of the two opt-outs is set.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import TYPE_CHECKING, Literal
from urllib.parse import parse_qs, unquote, urlsplit

if TYPE_CHECKING:
    from collections.abc import Mapping

State = Literal["local", "tls", "disabled", "plaintext", "unknown"]

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_MAYBE_PLAINTEXT = ("allow", "prefer")
_TLS_MODES = ("require", "verify-ca", "verify-full")
WARNING = ("%s may connect to a non-local PostgreSQL server without TLS; a later release will refuse it. Add ?sslmode=verify-full "
           "(with sslrootcert=<CA file> when the server's CA is private), add ?sslmode=disable to keep this connection in plaintext "
           "on a private network, or set PG_ALLOW_PLAINTEXT=1 for every connection")
UNKNOWN = "%s: cannot tell whether this connection uses TLS; set sslmode=require (or sslmode=disable for an in-network server) to say so"
# Callers rebuild configs on every use; without this the same line repeats many times per process.
_SEEN: set[tuple[str, str, str]] = set()
_SEEN_LOCK = threading.Lock()


class _NotModelled(Exception):
    """The URL uses a form whose target this module does not work out (a service file, hostaddr, an encoded separator ...)."""


def _stated_mode(url: str, env: Mapping[str, str]) -> str:
    """The sslmode the URL (its last one, read loosely, so even a URL a driver rejects counts) or else PGSSLMODE names."""
    query = url.partition("?")[2].partition("#")[0]
    said = [unquote(v) for k, _, v in (p.partition("=") for p in query.split("&")) if k == "sslmode"]
    return (said[-1] if said else env.get("PGSSLMODE", "")).lower()


def _asyncpg_target(url: str, env: Mapping[str, str]) -> tuple[list[str], str]:
    """The hosts and sslmode asyncpg (0.32) connects with: the authority host list, else ``?host=``, else ``PGHOST``, else its socket
    directories and localhost; a repeated query parameter keeps its last value."""
    parts = urlsplit(url)
    query = {k: v[-1] for k, v in parse_qs(parts.query, strict_parsing=True).items()} if parts.query else {}
    hostspec = parts.netloc.partition("@")[2] if "@" in parts.netloc else parts.netloc
    if "%" in hostspec or "service" in query or env.get("PGSERVICE") or "hostaddr" in query:
        raise _NotModelled
    spec = hostspec or query.get("host") or env.get("PGHOST") or ""
    hosts = [h[1:h.find("]")] if h.startswith("[") else h if h.startswith("/") else h.partition(":")[0]
             for h in (spec.split(",") if spec else ["/run/postgresql", "localhost"])]
    return hosts, query.get("sslmode") or env.get("PGSSLMODE") or "prefer"


def _libpq_target(url: str, env: Mapping[str, str]) -> tuple[list[str], str]:
    """The hosts and sslmode libpq (the db tools, through psycopg) connects with, as libpq itself parses the URL."""
    from psycopg.conninfo import (
        conninfo_to_dict,  # the db tools only: the services connect with asyncpg
    )

    netloc = urlsplit(url).netloc
    query = url.partition("?")[2].partition("#")[0].split("&")
    # SQLAlchemy joins a repeated host (libpq keeps the last); hostaddr pairs with host by position; a service entry can name anything
    if "%" in netloc.partition("@")[2] or sum(p.startswith("host=") for p in query) > 1:
        raise _NotModelled
    d = {k: str(v) for k, v in conninfo_to_dict(re.sub(r"^(postgres(?:ql)?)\+\w+://", r"\1://", url)).items()}
    if d.get("service") or env.get("PGSERVICE") or d.get("hostaddr") or env.get("PGHOSTADDR"):
        raise _NotModelled
    spec = d.get("host") or env.get("PGHOST") or ""
    mode = d.get("sslmode") or ("require" if d.get("requiressl") == "1" else "") or env.get("PGSSLMODE") or "prefer"
    return spec.split(","), mode   # an empty entry is libpq's default socket


Driver = Literal["asyncpg", "libpq"]


def _resolve(url: str, env: Mapping[str, str] | None, driver: Driver) -> tuple[State, str] | None:
    env = os.environ if env is None else env
    if not url.startswith(("postgresql://", "postgres://", "postgresql+", "postgres+")):
        return None
    # an explicit sslmode always decides, so a user can settle a URL this module cannot read
    stated = _stated_mode(url, env)
    if stated in _TLS_MODES:
        return "tls", ""
    try:
        hosts, mode = (_libpq_target if driver == "libpq" else _asyncpg_target)(url, env)
    except Exception:  # not modelled, or a parse this module cannot follow: a warning, never silence
        return ("disabled" if stated == "disable" else "unknown"), ""
    hosts = [h.lower() for h in hosts]
    where = ",".join(hosts)
    if all(not h or h.startswith("/") or h in _LOCAL_HOSTS for h in hosts):
        return "local", where
    # shortcut: libpq 16+ reads sslrootcert=system as verify-full but asyncpg does not, so it still warns; add sslmode to silence it
    if mode == "disable":
        return "disabled", where
    return ("plaintext" if mode in _MAYBE_PLAINTEXT else "tls"), where


def state(url: str, env: Mapping[str, str] | None = None, driver: Driver = "asyncpg") -> State | None:
    """How ``url`` reaches its server through ``driver``, or None for what is not a URL. ``env`` defaults to the process environment."""
    r = _resolve(url, env, driver)
    return r[0] if r else None


def note_plaintext(var: str, url: str, logger: logging.Logger | None = None, driver: Driver = "asyncpg") -> None:
    """Log once per process per (variable, effective hosts, state) when ``url`` may connect without TLS. Names the variable, never
    the URL."""
    r = _resolve(url, None, driver)
    if r is None or r[0] not in ("disabled", "plaintext", "unknown"):
        return
    s, where = r
    allowed = os.environ.get("PG_ALLOW_PLAINTEXT", "").strip().lower() in ("1", "true", "yes")
    key = ("*", "", "allowed") if allowed else (var, where, s)
    with _SEEN_LOCK:
        if key in _SEEN:
            return
        _SEEN.add(key)
    log = logger or logging.getLogger(__name__)
    if allowed:
        log.info("PG_ALLOW_PLAINTEXT=1: PostgreSQL connections without TLS are allowed for this process")
    elif s == "disabled":
        log.info("%s connects to PostgreSQL without TLS (sslmode=disable)", var)
    else:
        log.warning(UNKNOWN if s == "unknown" else WARNING, var)
