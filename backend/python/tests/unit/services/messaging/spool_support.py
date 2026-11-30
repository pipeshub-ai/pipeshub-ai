"""Shared fixtures for the record spool tests: an installed spool on a temp directory, and a loopback file server."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from aiohttp import web

from app.utils import spool as sp

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

MIB = 1024 * 1024


@pytest.fixture
def spool(tmp_path, monkeypatch) -> sp.RecordSpool:
    """A record spool on a temp directory with a 64 KiB threshold and a roomy budget, installed as the process's."""
    monkeypatch.setenv("INDEXING_SPOOL_THRESHOLD_BYTES", str(64 * 1024))
    monkeypatch.setattr(sp, "_free_bytes", lambda _root: 10**13)
    instance = sp.RecordSpool(str(tmp_path / "spool"), budget_bytes=10**10)
    sp.reset_counters()
    sp.set_record_spool(instance)
    yield instance
    sp.set_record_spool(None)
    instance.stop_sweeper()
    instance.close()
    sp.reset_counters()


def spool_files(spool: sp.RecordSpool) -> list[str]:
    try:
        return [n for n in os.listdir(spool.dir) if n.endswith(".rec")]
    except FileNotFoundError:
        return []


@pytest.fixture
async def serve(unused_tcp_port: int) -> AsyncIterator[Callable[[str, Callable], str]]:
    """``serve(path, handler)`` mounts a handler on a loopback server and returns the base URL."""
    routes: list[tuple[str, Callable]] = []
    app = web.Application()
    runner_holder: list[web.AppRunner] = []

    async def start() -> str:
        for path, handler in routes:
            app.router.add_get(path, handler)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
        runner_holder.append(runner)
        return f"http://127.0.0.1:{unused_tcp_port}"

    class Server:
        base = ""

        def add(self, path: str, handler: Callable) -> None:
            routes.append((path, handler))

        async def up(self) -> str:
            self.base = await start()
            return self.base

    server = Server()
    yield server  # type: ignore[misc]
    for runner in runner_holder:
        await runner.cleanup()
