"""The copy's state: one running ``platform.jobs`` row of kind ``graph_migration``, its progress a JSON object.

Every command attaches to the running job and goes on from its checkpoints. Only the process that runs the copy saves progress, and it saves
after the page's write committed, so a page written and not yet saved is written again (an upsert) and never skipped. The migrate login
(``PG_MIGRATE_URL``) runs the vetted job functions.
"""
from __future__ import annotations

import json
from typing import Any

import asyncpg

KIND = "graph_migration"
MAX_PROGRESS = 60_000      # job_checkpoint refuses more than 64 KiB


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
