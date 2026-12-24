"""The TLS floor for connections to the data stores (Redis, Neo4j, Qdrant).

Python's default context already refuses TLS 1.0 and 1.1, but a client that builds its own context, or a
store library that lowers the floor for an old server, would not; each store client sets it explicitly, so a
downgrade shows up as a failed handshake and not as a quietly weaker connection.
"""

from __future__ import annotations

import ssl
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

TLS_MIN_VERSION = ssl.TLSVersion.TLSv1_2


def store_ssl_context(ca_path: str | None, *, verify: bool = True) -> ssl.SSLContext:
    """A client context with the floor, trusting ``ca_path`` (or the system store when empty)."""
    context = ssl.create_default_context(cafile=ca_path or None)
    context.minimum_version = TLS_MIN_VERSION
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def env_flag(env: "Mapping[str, str]", name: str, *, default: bool) -> bool:
    """``true`` or ``false`` (any case; unset or empty is ``default``). Anything else is refused, so a misspelt TLS
    switch stops the start instead of quietly leaving the connection in plaintext."""
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw not in ("true", "false"):
        raise ValueError(f"{name}={raw!r}: expected true or false")
    return raw == "true"
