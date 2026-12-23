"""The store move's run: one ``platform.jobs`` row of kind ``store_migration`` and the one process that leads it.

The leader holds a session advisory lock on its own connection to the migrate login (``PG_MIGRATE_URL``, a direct address) and writes
the row only on that connection, through the vetted job functions. Each save is one statement that asserts the lock is held by the
session running it, so a session without the lock (another process, a pooled server connection, a session that ended) refuses
every time rather than overwriting the row: ``job_checkpoint`` replaces the whole progress. Every attach raises ``gen``, the token
the stores the run acts on outside this row check (the document store's flip refuses an older one).

No transaction is held open between saves: the graph's change feed hands out only changes below the cluster's oldest open
transaction, so a leader holding one would stall its own copy.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import asyncpg

if TYPE_CHECKING:
    from collections.abc import Callable

KIND = "store_migration"
RUN_LOCK = 0x73746F72_656D6F76      # one leader per install: "storemov"
MAX_PROGRESS = 60_000               # job_checkpoint refuses more than 64 KiB
HISTORY = 50
FAILURES = 10
EX_TEMPFAIL = 75                    # the wrapper resumes a run that ended with this code

# A bigint advisory key shows in pg_locks as classid (high half), objid (low half), objsubid 1.
_HELD = ("EXISTS (SELECT 1 FROM pg_catalog.pg_locks l WHERE l.locktype = 'advisory' AND l.pid = pg_backend_pid() AND l.granted "
         "AND l.objsubid = 1 AND ((l.classid::bigint << 32) | l.objid::bigint) = $1)")
_PID = "/* pipeshub:store_migrate.backend */ SELECT pg_backend_pid()"
_LOCK = "/* pipeshub:store_migrate.lock */ SELECT pg_try_advisory_lock($1)"
_IS_HELD = f"/* pipeshub:store_migrate.held */ SELECT {_HELD}"
_RUNNING = ("/* pipeshub:store_migrate.running */ SELECT j.id, j.progress FROM platform.jobs j "
            "WHERE j.kind = $1 AND j.status = 'running' ORDER BY j.id DESC LIMIT 1")
_START = "/* pipeshub:store_migrate.job_start */ SELECT platform.job_start($1)"
_SAVE = f"/* pipeshub:store_migrate.save */ SELECT platform.job_checkpoint($2, $3) AS ok WHERE {_HELD}"
_FINISH = f"/* pipeshub:store_migrate.finish */ SELECT platform.job_finish($2, $3) AS ok WHERE {_HELD}"


class RunRunning(RuntimeError):
    """Another process leads the run."""


class PooledConnection(RuntimeError):
    """``PG_MIGRATE_URL`` reaches PostgreSQL through a transaction pooler, where the leader's session lock does not hold."""


class LeadershipLost(RuntimeError):
    """This process no longer leads the run: its session ended or never held the lock. It must stop."""


class NoRun(RuntimeError):
    """No run is in progress; plan one first."""


class RunMismatch(RuntimeError):
    """The run in progress is not the one asked for (another scope)."""


class RunEnded(RuntimeError):
    """The run's job is no longer running (it was finished or reset)."""


def asyncpg_url(url: str) -> str:
    """The migrate URL is written for SQLAlchemy (``postgresql+psycopg://``); asyncpg takes the plain scheme."""
    scheme, sep, rest = url.partition("://")
    return f"{scheme.split('+', 1)[0]}{sep}{rest}"


@dataclass
class Run:
    job: int
    progress: dict[str, Any]

    @property
    def gen(self) -> int:
        return int(self.progress["gen"])

    def note(self, kind: str, **fields: Any) -> None:  # noqa: ANN401
        """Keep the last transitions and failures in the row, capped, so it stays a few KiB however long the run goes on."""
        key, cap = ("failures", FAILURES) if kind == "failure" else ("history", HISTORY)
        self.progress[key] = [*self.progress.get(key, []), fields][-cap:]


def _fail_stop() -> None:
    sys.stderr.write(json.dumps({"event": "store_migrate.leadership_lost"}) + "\n")
    sys.stderr.flush()
    os._exit(EX_TEMPFAIL)


class JobsRunStore:
    """The run row in ``platform.jobs``, written only by the process holding ``RUN_LOCK``."""

    def __init__(self, url: str) -> None:
        self._url = asyncpg_url(url)
        self._con: asyncpg.Connection | None = None
        self._io = asyncio.Lock()          # one statement at a time on the leader's connection (the watchdog shares it)
        self.backend_pid: int | None = None

    async def _c(self) -> asyncpg.Connection:
        if self._con is None:
            self._con = await asyncpg.connect(self._url)
            self.backend_pid = await self._con.fetchval(_PID)
        return self._con

    async def close(self) -> None:
        if self._con is not None:
            con, self._con = self._con, None
            await con.close(timeout=5)

    async def attach(self, scope_id: str, *, start: dict[str, Any] | None = None) -> Run:
        """Lead the run in progress, or start one from ``start``; the generation goes up by one either way."""
        async with self._io:
            con = await self._c()
            got = await con.fetchval(_LOCK, RUN_LOCK)
            if await con.fetchval(_PID) != self.backend_pid:
                raise PooledConnection("PG_MIGRATE_URL must be a direct address to PostgreSQL, not a transaction pooler: the run's lock is a session lock")
            if not got:
                raise RunRunning("another process leads the store move; wait for it to end, or stop it")
            try:
                return await self._lead(con, scope_id, start)
            except BaseException:
                with contextlib.suppress(asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
                    await con.execute("/* pipeshub:store_migrate.unlock */ SELECT pg_advisory_unlock($1)", RUN_LOCK)
                raise

    async def _lead(self, con: asyncpg.Connection, scope_id: str, start: dict[str, Any] | None) -> Run:
        row = await con.fetchrow(_RUNNING, KIND)
        progress = json.loads(row["progress"]) if row is not None and row["progress"] else {}
        if row is not None and progress and progress.get("scope") != scope_id:
            raise RunMismatch(f"the store move in progress covers {progress.get('scope')!r}, not {scope_id!r}")
        if not progress:                 # none running, or one whose first save never landed
            if start is None:
                raise NoRun("no store move is in progress; plan one first")
            job = row["id"] if row is not None else await con.fetchval(_START, KIND)
            progress = {**start, "version": 1, "scope": scope_id, "gen": 0}
        else:
            job = row["id"]
        progress["gen"] = int(progress.get("gen", 0)) + 1
        progress["leader"] = {"host": socket.gethostname(), "pid": os.getpid(), "since": time.time()}
        run = Run(job, progress)
        await self._write(_SAVE, run.job, json.dumps(progress, sort_keys=True))
        return run

    async def save(self, run: Run) -> None:
        text = json.dumps(run.progress, sort_keys=True)
        if len(text) > MAX_PROGRESS:
            raise ValueError(f"the run's progress is {len(text)} bytes; the job keeps at most {MAX_PROGRESS}")
        async with self._io:
            await self._write(_SAVE, run.job, text)

    async def finish(self, run: Run, status: str) -> None:
        async with self._io:
            await self._write(_FINISH, run.job, status)

    async def _write(self, sql: str, job: int, value: str) -> None:
        try:
            row = await (await self._c()).fetchrow(sql, RUN_LOCK, job, value)
        except (asyncpg.ConnectionDoesNotExistError, asyncpg.InterfaceError, ConnectionError, OSError) as e:
            raise LeadershipLost("the leader's connection ended") from e
        except asyncpg.AdminShutdownError as e:
            raise LeadershipLost("the leader's session was ended") from e
        if row is None:
            raise LeadershipLost("this session does not hold the run's lock")
        if not row["ok"]:
            raise RunEnded(f"the store move's job {job} is no longer running")

    async def watch(self, *, on_lost: Callable[[], None] = _fail_stop, every: float = 5.0) -> None:
        """Until the lock is gone: then ``on_lost`` (by default the process ends at once, with ``EX_TEMPFAIL``)."""
        while True:
            await asyncio.sleep(every)
            try:
                async with self._io:
                    held = await asyncio.wait_for((await self._c()).fetchval(_IS_HELD, RUN_LOCK), timeout=max(every, 1.0))
            except (asyncpg.PostgresError, asyncpg.InterfaceError, ConnectionError, OSError, TimeoutError):
                held = False
            if not held:
                on_lost()
                return
