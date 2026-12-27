"""Fault tests of the PostgreSQL-only stack on a throwaway cluster and PgBouncer (``KERNEL_TEST_PG_BINS``, ``KERNEL_TEST_PGBOUNCER``,
``KERNEL_TEST_MIGRATE_PYTHON``, as tests/integration/db). The cluster is restarted and stopped by the tests, so they run in a pytest
process of their own (pg-runtime.yml), never next to other suites on the same cluster."""
from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.request
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.db.conftest import _free_port, cluster, env  # noqa: F401 - the fixtures of the throwaway cluster
from tests.integration.pg_fault.load import Stack

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.integration.db.conftest import Cluster, Env


def pg_ctl(c: Cluster, *args: str) -> None:
    # -l on every start: a server started without it keeps our captured stdout open, and run() never returns
    log = ("-l", str(c.root / "log")) if {"start", "restart"} & set(args) else ()
    subprocess.run([f"{c.bin}/pg_ctl", "-D", str(c.root / "data"), "-w", "-t", "120", *log, *args], check=True, capture_output=True)


def start_server(c: Cluster) -> None:
    """Start the cluster with the options the ``cluster`` fixture gave it."""
    pg_ctl(c, "-o", f"-p {c.port} -k {c.root} -c listen_addresses=127.0.0.1 -c max_connections=200", "start")


@pytest.fixture
def stack(env: Env, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stack]:  # noqa: F811
    # as deployment/docker-compose/postgres/pgbouncer.ini: a client waits at most 5 s for a server connection, a failed login is retried after 2 s
    port = env.start_bouncer(pool_size=10, settings={"query_wait_timeout": 5, "server_login_retry": 2})
    base = f"127.0.0.1:{env.cluster.port}/{env.db}"
    s = Stack(env.dsn, env.cluster.port, port, f"postgresql://postgres@{base}", f"postgresql+psycopg://pipeshub_migrate@{base}")
    for k, v in s.environ().items():
        monkeypatch.setenv(k, v)
    yield s
    # a test that failed mid-outage leaves the server down; the next test (and the fixture's own clean-up) needs it
    if subprocess.run([f"{env.cluster.bin}/pg_ctl", "-D", str(env.cluster.root / "data"), "status"], capture_output=True).returncode:
        start_server(env.cluster)


# Toxiproxy 2.13.0 (linux/amd64 and arm64), pinned by digest; the faults job pulls it
TOXIPROXY_IMAGE = "ghcr.io/shopify/toxiproxy:2.13.0@sha256:5d3dae09bc185dcc5ff6cf43abf6062a4a720aff0c4306a471e773acdcd107aa"


class Toxiproxy:
    """A Toxiproxy server in a throwaway container on the host network, driven through its HTTP API: a proxy per address, toxics on them."""

    def __init__(self, api: int) -> None:
        self.api = api
        self.upstreams: dict[str, int] = {}  # proxy name -> the port it forwards to

    def call(self, method: str, path: str, body: dict | None = None) -> object:
        req = urllib.request.Request(f"http://127.0.0.1:{self.api}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def proxy(self, name: str, upstream: int) -> int:
        """A proxy that forwards a free local port to ``upstream``; returns the port."""
        port = _free_port(64000)
        self.upstreams[name] = upstream
        self.call("POST", "/proxies", {"name": name, "listen": f"127.0.0.1:{port}", "upstream": f"127.0.0.1:{upstream}", "enabled": True})
        return port

    def toxic(self, proxy: str, kind: str, stream: str = "downstream", **attributes: int) -> None:
        self.call("POST", f"/proxies/{proxy}/toxics", {"name": f"{kind}_{stream}", "type": kind, "stream": stream, "toxicity": 1.0,
                                                      "attributes": attributes})

    def enabled(self, proxy: str, on: bool) -> None:
        self.call("POST", f"/proxies/{proxy}", {"enabled": on})

    def reset(self) -> None:
        """Every proxy enabled again, every toxic removed."""
        self.call("POST", "/reset")


@pytest.fixture
def toxiproxy() -> Iterator[Toxiproxy]:
    if shutil.which("docker") is None:
        pytest.skip("needs docker for the Toxiproxy container")
    name, api = f"pg-fault-toxiproxy-{uuid.uuid4().hex[:8]}", _free_port(64000)
    subprocess.run(["docker", "run", "-d", "--name", name, "--network", "host", TOXIPROXY_IMAGE, "-host", "127.0.0.1", "-port", str(api)],
                   check=True, capture_output=True)
    try:
        t = Toxiproxy(api)
        for _ in range(100):
            try:
                t.call("GET", "/proxies")
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError(f"Toxiproxy did not answer on {api}")
        yield t
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
