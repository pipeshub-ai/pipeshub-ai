"""Where the kv integration tests find Redis and etcd, and what a missing one means.

The rule of tests/integration/real_graph.py: a backend the job configured (CI sets its variable) that cannot be reached
fails the test, because a skipped CAS test proves nothing; with the variable unset (a laptop or the no-infra run of
scripts/verify.sh) the test is skipped.
"""
from __future__ import annotations

import os
import socket
from typing import NoReturn

import pytest

REQUIRED_WHEN_SET = {"redis": "REDIS_IT_HOST", "etcd": "ETCD_IT_URL"}

REDIS_HOST = os.environ.get("REDIS_IT_HOST", "localhost")
REDIS_PORT = int(os.environ.get("REDIS_IT_PORT", "6389"))
ETCD_URL = os.environ.get("ETCD_IT_URL", "http://localhost:2389")


def etcd_address(url: str = ETCD_URL) -> tuple[str, int]:
    host, _, port = url.split("://")[-1].partition(":")
    return host, int(port)


def require(backend: str) -> None:
    """Return when ``backend`` accepts a connection; otherwise fail or skip as the module docstring says."""
    host, port = (REDIS_HOST, REDIS_PORT) if backend == "redis" else etcd_address()
    try:
        with socket.create_connection((host, port), timeout=2):
            return
    except OSError as error:
        backend_unavailable(backend, error)


def backend_unavailable(backend: str, error: BaseException) -> NoReturn:
    variable = REQUIRED_WHEN_SET[backend]
    if os.environ.get(variable):
        pytest.fail(f"{backend} is configured ({variable}={os.environ[variable]}) but could not be used: {error!r}")
    pytest.skip(f"{backend} not available (set {variable} to require it): {error}")
