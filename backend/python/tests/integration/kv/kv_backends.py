"""Where the kv integration tests find Redis and etcd: only where a variable says (tests/support/it_backends.py)."""
from __future__ import annotations

import os
import socket

from tests.support import it_backends

VARIABLE = {"redis": "REDIS_IT_HOST", "etcd": "ETCD_IT_URL"}

REDIS_HOST = it_backends.configured("REDIS_IT_HOST") or ""
REDIS_PORT = int(os.environ.get("REDIS_IT_PORT", "6389"))
ETCD_URL = it_backends.configured("ETCD_IT_URL") or ""


def etcd_address(url: str = ETCD_URL) -> tuple[str, int]:
    host, _, port = url.split("://")[-1].partition(":")
    return host, int(port)


def require(backend: str) -> None:
    """Return when ``backend`` accepts a connection; skip when its variable is unset, fail when it is unreachable."""
    it_backends.endpoint(VARIABLE[backend])
    host, port = (REDIS_HOST, REDIS_PORT) if backend == "redis" else etcd_address()
    try:
        with socket.create_connection((host, port), timeout=2):
            return
    except OSError as error:
        it_backends.unavailable(VARIABLE[backend], error)
