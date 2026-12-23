"""Whether a PostgreSQL URL may connect to a non-local server without TLS, as libpq and asyncpg read it, and the one warning for it.

Standard library only: the migration image (``backend/db/Dockerfile``) copies this file and ``db`` loads it by path, so the runtime,
``db.migrate`` and ``db.bootstrap_roles`` share one classifier and one text. The Node runtime has its own (``libs/db/pool.ts``),
because node-pg reads ``sslmode`` differently.

* No ``sslmode`` in the URL means ``PGSSLMODE``, and without that ``prefer``, which falls back to plaintext. ``allow`` and
  ``prefer`` may connect without TLS, so they warn.
* An explicit ``sslmode=disable`` is the URL's own choice: it is logged once at info, never as a warning.
* ``PG_ALLOW_PLAINTEXT=1`` allows plaintext for every URL of the process, which is logged once.

A later release refuses what warns today, unless one of the two opt-outs is set.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Literal
from urllib.parse import parse_qs, urlsplit

State = Literal["local", "tls", "disabled", "plaintext"]

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_MAYBE_PLAINTEXT = ("allow", "prefer")
WARNING = ("%s may connect to a non-local PostgreSQL server without TLS; a later release will refuse it. Add ?sslmode=verify-full "
           "(with sslrootcert=<CA file> when the server's CA is private), add ?sslmode=disable to keep this connection in plaintext "
           "on a private network, or set PG_ALLOW_PLAINTEXT=1 for every connection")
# Callers rebuild configs on every use; without this the same line repeats many times per process.
_SEEN: set[tuple[str, str, str]] = set()
_SEEN_LOCK = threading.Lock()


def state(url: str, env: dict[str, str] | None = None) -> State | None:
    """How ``url`` reaches its server, or None for what is not a URL. Pure: ``env`` defaults to the process environment."""
    env = os.environ if env is None else env
    try:
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        host = (query.get("host") or [(parts.hostname or "")])[0].lower()
    except ValueError:
        return None
    if not parts.scheme.startswith("postgres"):
        return None
    if not host or host.startswith("/") or host in _LOCAL_HOSTS:
        return "local"
    # shortcut: libpq 16+ reads sslrootcert=system as verify-full but asyncpg does not, so it still warns; add sslmode to silence it
    mode = (query.get("sslmode") or [""])[0] or env.get("PGSSLMODE", "") or "prefer"
    if mode == "disable":
        return "disabled"
    return "plaintext" if mode in _MAYBE_PLAINTEXT else "tls"


def note_plaintext(var: str, url: str, logger: logging.Logger | None = None) -> None:
    """Log once per process per (variable, host, state) when ``url`` may connect without TLS. Names the variable, never the URL."""
    s = state(url)
    if s not in ("disabled", "plaintext"):
        return
    allowed = os.environ.get("PG_ALLOW_PLAINTEXT", "").strip().lower() in ("1", "true", "yes")
    key = ("*", "", "allowed") if allowed else (var, urlsplit(url).hostname or "", s)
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
        log.warning(WARNING, var)
