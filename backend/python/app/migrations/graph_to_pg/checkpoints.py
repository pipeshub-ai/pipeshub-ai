"""The copy's state: one running ``platform.jobs`` row of kind ``graph_migration``, its progress a JSON object.

Every command attaches to the running job and goes on from its checkpoints. One process at a time may change it: it holds a session
advisory lock, which PostgreSQL releases when the process ends however it ends, so a killed copy can be resumed at once. That process saves
after the page's write committed, so a page written and not yet saved is written again (an upsert) and never skipped. The migrate login
(``PG_MIGRATE_URL``) runs the vetted job functions. It must be a direct address: through a transaction-pooling PgBouncer the session lock
would stay on a pooled server connection, so ``lock`` refuses a connection whose server process changes between statements.
"""
from __future__ import annotations

import json
from typing import Any

import asyncpg

KIND = "graph_migration"
MAX_PROGRESS = 60_000      # job_checkpoint refuses more than 64 KiB
LOCK = 0x67726170_68327067      # one copier per install: the lock's key, "graph2pg"


class CopyRunning(RuntimeError):
    """Another process holds the copy's lock."""


class PooledConnection(RuntimeError):
    """``PG_MIGRATE_URL`` reaches PostgreSQL through a transaction pooler, where the copy's session lock does not hold."""


def asyncpg_url(url: str) -> str:
    """The migrate URL is written for SQLAlchemy (``postgresql+psycopg://``); asyncpg takes the plain scheme."""
    scheme, sep, rest = url.partition("://")
    return f"{scheme.split('+', 1)[0]}{sep}{rest}"


class CheckpointStore:
    def __init__(self, url: str) -> None:
        self._url = asyncpg_url(url)
        self._con: asyncpg.Connection | None = None
        self.job: int | None = None

    async def _c(self) -> asyncpg.Connection:
        if self._con is None:
            self._con = await asyncpg.connect(self._url)
        return self._con

    async def close(self) -> None:
        if self._con is not None:
            await self._con.close()
            self._con = None

    async def lock(self) -> None:
        """Take the copy's lock for this process; raises ``CopyRunning`` when another process holds it."""
        con = await self._c()
        pid = await con.fetchval("/* pipeshub:graph_to_pg.backend */ SELECT pg_backend_pid()")
        got = await con.fetchval("/* pipeshub:graph_to_pg.lock */ SELECT pg_try_advisory_lock($1)", LOCK)
        if await con.fetchval("/* pipeshub:graph_to_pg.backend */ SELECT pg_backend_pid()") != pid:
            raise PooledConnection("PG_MIGRATE_URL must be a direct address to PostgreSQL, not a transaction pooler: the copy's lock is a session lock")
        if not got:
            raise CopyRunning("another graph copy process is running (bulk, verify, fill or reset); wait for it to end, or stop it")

    async def running(self) -> dict[str, Any] | None:
        """The running job's progress, attaching to it; None when none runs."""
        row = await (await self._c()).fetchrow(
            "/* pipeshub:graph_to_pg.job_running */ SELECT j.id, j.progress FROM platform.jobs j WHERE j.kind = $1 AND j.status = 'running' ORDER BY j.id DESC LIMIT 1", KIND)
        if row is None:
            return None
        self.job = row["id"]
        return json.loads(row["progress"]) if row["progress"] else {}

    async def start(self, progress: dict[str, Any]) -> None:
        self.job = await (await self._c()).fetchval("/* pipeshub:graph_to_pg.job_start */ SELECT platform.job_start($1)", KIND)
        await self.save(progress)

    async def save(self, progress: dict[str, Any]) -> None:
        text = json.dumps(progress, sort_keys=True)
        if len(text) > MAX_PROGRESS:
            raise ValueError(f"the copy's progress is {len(text)} bytes; the job keeps at most {MAX_PROGRESS}")
        if not await (await self._c()).fetchval("/* pipeshub:graph_to_pg.job_checkpoint */ SELECT platform.job_checkpoint($1, $2)", self.job, text):
            raise RuntimeError("the copy's job is no longer running (ended by a reset?)")

    async def finish(self, status: str) -> None:
        await (await self._c()).fetchval("/* pipeshub:graph_to_pg.job_finish */ SELECT platform.job_finish($1, $2)", self.job, status)

    async def analyze(self) -> None:
        """Autovacuum never analyzes a partitioned parent, and a bulk load changes every distribution the planner reads."""
        await (await self._c()).execute("/* pipeshub:graph_to_pg.analyze */ ANALYZE graph.nodes, graph.edges")
