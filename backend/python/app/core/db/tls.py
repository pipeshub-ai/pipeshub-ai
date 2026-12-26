"""Whether a PostgreSQL URL may connect to a non-local server without TLS, as libpq and asyncpg read it, and the one warning for it.

Standard library only: the migration image (``backend/db/Dockerfile``) copies this file and ``db`` loads it by path, so the runtime,
``db.migrate`` and ``db.bootstrap_roles`` share one classifier and one text. The Node runtime has its own (``libs/db/pool.ts``),
because node-pg reads ``sslmode`` differently.

* Each URL is read as the driver that uses it reads it: asyncpg for the services, libpq for the db tools (``driver="libpq"``).
  That decides the host (authority, ``?host=``, ``PGHOST``; every host of a list must be local) and the sslmode.
* No ``sslmode`` in the URL means ``PGSSLMODE``, and without that ``prefer``, which falls back to plaintext. ``allow`` and
  ``prefer`` may connect without TLS, so they warn.
* One reading of the URL's parts (``_tokens``) serves every check. What drivers, or SQLAlchemy in front of them, read
  differently is ``unknown`` and warns, whatever sslmode says: a control character or edge whitespace, a service (the URL's or
  ``PGSERVICE``), a ``%`` in the host part or in a query key, a stray ``@``, a repeated query key, a fragment. Only then does an explicit
  ``sslmode=require``/``verify-ca``/``verify-full`` (TLS) or ``disable`` in the URL or ``PGSSLMODE`` decide. A target this
  module does not model (``hostaddr``, a parse it cannot follow) is ``unknown`` too, unless that sslmode decided.
* An explicit ``sslmode=disable`` is the URL's own choice: it is logged once at info, never as a warning.
* ``PG_ALLOW_PLAINTEXT=1`` allows plaintext for every URL of the process, which is logged once.
* ``sslrootcert=system`` (the URL's, else ``PGSSLROOTCERT``) is ``system_ca`` for asyncpg, whatever sslmode says: asyncpg opens a file
  named ``system`` and cannot verify the server. It warns even with ``PG_ALLOW_PLAINTEXT``. libpq (the db tools) reads it as its CA store.

A later release refuses what warns today, unless one of the two opt-outs is set.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import TYPE_CHECKING, Literal, NamedTuple
from urllib.parse import parse_qs, parse_qsl, urlsplit

if TYPE_CHECKING:
    from collections.abc import Mapping

State = Literal["local", "tls", "disabled", "plaintext", "unknown", "system_ca"]

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_MAYBE_PLAINTEXT = ("allow", "prefer")
_TLS_MODES = ("require", "verify-ca", "verify-full")
# asyncpg never reads the system's CA store, so verify-full needs a CA file even for a public CA; "set, once each" because a URL may
# already have a query and a repeated key is "unknown". pool.ts words all three texts the same.
WARNING = ("%s may connect to a non-local PostgreSQL server without TLS; a later release will refuse it. Set sslmode=verify-full and "
           "sslrootcert=<CA file> in the URL's query, once each (for a public CA, the image's bundle /etc/ssl/certs/ca-certificates.crt), "
           "or sslmode=disable to keep this connection in plaintext on a private network; or set PG_ALLOW_PLAINTEXT=1 for every "
           "connection")
UNKNOWN = ("%s: cannot tell whether this connection uses TLS; give the URL a plain host with no service and a single sslmode=require "
           "(or sslmode=disable for an in-network server), or set PG_ALLOW_PLAINTEXT=1 to accept the connection as it is")
SYSTEM_CA = ("%s: sslrootcert=system is read only by libpq; asyncpg and node-pg read it as a file named system and cannot verify the "
             "server. Set sslrootcert to a CA file path (for a public CA, the image's bundle /etc/ssl/certs/ca-certificates.crt)")
# Every environment variable this module reads; the tests clear exactly these.
ENV_VARS = ("PGHOST", "PGHOSTADDR", "PGSSLMODE", "PGSERVICE", "PGSSLROOTCERT", "PG_ALLOW_PLAINTEXT")
_SCHEME = re.compile(r"postgres(?:ql)?(?:\+\w+)?://", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")  # Unicode Cc, as pool.ts's \p{Cc}
# The whitespace either runtime trims that is not a control character: str.isspace() plus U+FEFF (which JS trim() removes);
# pool.ts's TLS_EDGE_SPACE is the same set.
EDGE_SPACE = " \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
# Callers rebuild configs on every use; without this the same line repeats many times per process.
_SEEN: set[tuple[str, str, str]] = set()
_SEEN_LOCK = threading.Lock()


class _NotModelled(Exception):
    """The URL uses a form whose target this module does not work out (a service file, hostaddr, an encoded separator ...)."""


class _Url(NamedTuple):
    hostspec: str            # the authority after its userinfo, split at the first "@" as asyncpg and libpq do
    keys: list[str]          # the query keys as written, in order
    query: dict[str, str]    # the query, decoded
    odd: bool                # a control character or edge whitespace, an "@" past the userinfo separator, or a fragment


def _tokens(url: str) -> _Url | None:
    """The one reading of a URL's parts that every check shares, or None for what is not a PostgreSQL URL."""
    # recognised without control characters and edge whitespace, which then make it odd: drivers strip them unevenly
    core = _CONTROL.sub("", url).strip(EDGE_SPACE)
    m = _SCHEME.match(core)
    if not m:
        return None
    rest, fragment, _ = core[m.end():].partition("#")
    rest, _, query = rest.partition("?")
    netloc = rest.partition("/")[0]
    keys = [p.partition("=")[0] for p in query.split("&")] if query else []
    return _Url(netloc.partition("@")[2] if "@" in netloc else netloc, keys, dict(parse_qsl(query, keep_blank_values=True)),
                core != url or bool(fragment) or url.count("@") > ("@" in netloc))


def _hidden(t: _Url, env: Mapping[str, str]) -> bool:
    """True when drivers (or SQLAlchemy, which joins a repeated key) may resolve the target or sslmode differently, or a service
    entry may name anything: then no sslmode settles it."""
    return (t.odd or "%" in t.hostspec or any("%" in k for k in t.keys) or len(set(t.keys)) < len(t.keys)
            or "service" in t.keys or bool(env.get("PGSERVICE")))


def _asyncpg_target(url: str, t: _Url, env: Mapping[str, str]) -> tuple[list[str], str]:
    """The hosts and sslmode asyncpg (0.32) connects with: the authority host list, else ``?host=``, else ``PGHOST``, else its socket
    directories and localhost."""
    if t.keys:
        parse_qs(urlsplit(url).query, strict_parsing=True)  # raises where asyncpg refuses the query
    if "hostaddr" in t.query:
        raise _NotModelled
    spec = t.hostspec or t.query.get("host") or env.get("PGHOST") or ""
    hosts = [h[1:h.find("]")] if h.startswith("[") else h if h.startswith("/") else h.partition(":")[0]
             for h in (spec.split(",") if spec else ["/run/postgresql", "localhost"])]
    return hosts, t.query.get("sslmode") or env.get("PGSSLMODE") or "prefer"


def _libpq_target(url: str, _t: _Url, env: Mapping[str, str]) -> tuple[list[str], str]:
    """The hosts and sslmode libpq (the db tools, through psycopg) connects with, as libpq itself parses the URL."""
    from psycopg.conninfo import (
        conninfo_to_dict,  # the db tools only: the services connect with asyncpg
    )

    d = {k: str(v) for k, v in conninfo_to_dict(re.sub(r"^(postgres(?:ql)?)\+\w+://", r"\1://", url)).items()}
    if d.get("hostaddr") or env.get("PGHOSTADDR"):  # hostaddr pairs with host by position
        raise _NotModelled
    spec = d.get("host") or env.get("PGHOST") or ""
    mode = d.get("sslmode") or ("require" if d.get("requiressl") == "1" else "") or env.get("PGSSLMODE") or "prefer"
    return spec.split(","), mode   # an empty entry is libpq's default socket


Driver = Literal["asyncpg", "libpq"]


def _resolve(url: str, env: Mapping[str, str] | None, driver: Driver) -> tuple[State, str] | None:
    env = os.environ if env is None else env
    t = _tokens(url)
    if t is None:
        return None
    if _hidden(t, env):
        return "unknown", ""
    if driver == "asyncpg" and t.query.get("sslrootcert", env.get("PGSSLROOTCERT")) == "system":   # asyncpg's precedence
        return "system_ca", ""
    # then an explicit sslmode decides, so a user can settle a target this module does not model
    stated = (t.query.get("sslmode") or env.get("PGSSLMODE", "")).lower()
    if stated in _TLS_MODES:
        return "tls", ""
    try:
        hosts, mode = (_libpq_target if driver == "libpq" else _asyncpg_target)(url, t, env)
    except Exception:  # not modelled, or a parse this module cannot follow: a warning, never silence
        return ("disabled" if stated == "disable" else "unknown"), ""
    hosts = [h.lower() for h in hosts]
    where = ",".join(hosts)
    if all(not h or h.startswith("/") or h in _LOCAL_HOSTS for h in hosts):
        return "local", where
    # shortcut: libpq 16+ reads sslrootcert=system as verify-full, but older libpq reads it as a file, so with no sslmode it still warns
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
    if r is None or r[0] not in ("disabled", "plaintext", "unknown", "system_ca"):
        return
    s, where = r
    allowed = s != "system_ca" and os.environ.get("PG_ALLOW_PLAINTEXT", "").strip().lower() in ("1", "true", "yes")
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
        log.warning({"unknown": UNKNOWN, "system_ca": SYSTEM_CA}.get(s, WARNING), var)
