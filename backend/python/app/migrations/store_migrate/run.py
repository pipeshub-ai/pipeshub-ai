"""The store move's run: one ``platform.jobs`` row of kind ``store_migration`` and the one process that leads it.

The leader holds a session advisory lock on its own connection to the migrate login (``PG_MIGRATE_URL``, a direct address: a
connection whose backend PID is not the one in its startup key, as through a pooler or proxy, is refused) and writes the row only on
that connection, through the vetted job functions. Every attach raises ``gen``. Each save is one statement that
asserts both that the session running it holds the lock and that the row still carries this leader's ``gen``: a session without
the lock (another process, a session that ended) refuses, and so does an older leader whose server session a pooler handed to a
newer one. ``job_checkpoint`` replaces the whole progress, so neither may
write. ``gen`` is also the token the stores the run acts on outside this row check (the document store's flip refuses an older one).

No transaction is held open between saves: the graph's change feed hands out only changes below the cluster's oldest open
transaction, so a leader holding one would stall its own copy.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import asyncpg

if TYPE_CHECKING:
    from collections.abc import Callable

KIND = "store_migration"
RUN_LOCK = 0x73746F72_656D6F76      # one leader per install: "storemov"
MAX_PROGRESS = 60_000               # job_checkpoint refuses more than 64 KiB
HISTORY = 50
FAILURES = 10
EX_TEMPFAIL = 75                    # the wrapper resumes a run that ended with this code
CLOSE_WAIT_S = 5.0                  # how long close() waits for the statement in hand before it ends the session anyway

# A bigint advisory key shows in pg_locks as classid (high half), objid (low half), objsubid 1.
_HELD = ("EXISTS (SELECT 1 FROM pg_catalog.pg_locks l WHERE l.locktype = 'advisory' AND l.pid = pg_backend_pid() AND l.granted "
         "AND l.objsubid = 1 AND ((l.classid::bigint << 32) | l.objid::bigint) = $1)")
_PID = "/* pipeshub:store_migrate.backend */ SELECT pg_backend_pid()"
_LOCK = "/* pipeshub:store_migrate.lock */ SELECT pg_try_advisory_lock($1)"
_IS_HELD = f"/* pipeshub:store_migrate.held */ SELECT {_HELD}"
_RUNNING = ("/* pipeshub:store_migrate.running */ SELECT j.id, j.progress FROM platform.jobs j "
            "WHERE j.kind = $1 AND j.status = 'running' ORDER BY j.id DESC LIMIT 1")
_START = "/* pipeshub:store_migrate.job_start */ SELECT platform.job_start($1)"
# The generation check needs no row lock: only the session holding RUN_LOCK passes _HELD, and a session runs one statement at a time,
# so every save that reaches this check sees the one before it.
_GEN = "EXISTS (SELECT 1 FROM platform.jobs j WHERE j.id = $2 AND COALESCE((j.progress->>'gen')::bigint, 0) = $4)"
_SAVE = f"/* pipeshub:store_migrate.save */ SELECT platform.job_checkpoint($2, $3) AS ok WHERE {_HELD} AND {_GEN}"
_FINISH = f"/* pipeshub:store_migrate.finish */ SELECT platform.job_finish($2, $3) AS ok WHERE {_HELD} AND {_GEN}"


class RunRunning(RuntimeError):
    """Another process leads the run."""


class PooledConnection(RuntimeError):
    """``PG_MIGRATE_URL`` reaches PostgreSQL through a connection pooler or proxy, where the leader's session lock would bind a
    server session rather than this process."""


class LeadershipLost(RuntimeError):
    """This process no longer leads the run: its session ended, never held the lock, or a newer leader attached. It must stop."""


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

    def note(self, kind: str, **fields: Any) -> None:
        """Keep the last transitions and failures in the row, capped, so it stays a few KiB however long the run goes on."""
        key, cap = ("failures", FAILURES) if kind == "failure" else ("history", HISTORY)
        self.progress[key] = [*self.progress.get(key, []), fields][-cap:]


class RunStore(Protocol):
    """Where the run's row lives and who leads it. ``JobsRunStore`` is this build's."""

    async def attach(self, scope_id: str, *, start: dict[str, Any] | None = None) -> Run: ...

    async def save(self, run: Run) -> None: ...

    async def finish(self, run: Run, status: str) -> None: ...

    async def close(self) -> None: ...


def _fail_stop() -> None:
    try:
        sys.stderr.write(json.dumps({"event": "store_migrate.leadership_lost"}) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):                     # a closed or broken stderr must not keep a lost leader running
        pass
    finally:
        os._exit(EX_TEMPFAIL)


class JobsRunStore:
    """The run row in ``platform.jobs``, written only by the process holding ``RUN_LOCK``."""

    def __init__(self, url: str) -> None:
        self._url = asyncpg_url(url)
        self._con: asyncpg.Connection | None = None
        self._io = asyncio.Lock()          # one statement at a time on the leader's connection (the watchdog shares it)
        self.backend_pid: int | None = None
        self._leads = False
        self._closing = False              # set by close(): nothing connects again, and the watchdog stops without firing

    async def _c(self) -> asyncpg.Connection:
        if self._con is None:
            if self._closing:
                raise LeadershipLost("the run store is closed")
            con = await asyncpg.connect(self._url)
            try:
                if self._closing:
                    raise LeadershipLost("the run store was closed while it connected")
                pid = await con.fetchval(_PID)
                # a pooler or proxy answers the startup with its own key, so the PID there is not the backend's
                if pid != con.get_server_pid():
                    raise PooledConnection("PG_MIGRATE_URL must be the direct address of the PostgreSQL server: any connection pooler "
                                           "or proxy is refused, because the run's lock is a session lock")
            except BaseException:
                con.terminate()
                raise
            self._con, self.backend_pid = con, pid
        return self._con

    async def close(self) -> None:
        """Let the run go: after the statement in hand (the watchdog's too), so nothing reconnects. A statement that does not end
        within ``CLOSE_WAIT_S``, or a cancelled close, ends the session at once: its lock goes with it, and that statement fails."""
        self._closing = True
        con = None
        try:
            async with asyncio.timeout(CLOSE_WAIT_S):
                async with self._io:
                    con, self._con, self._leads = self._con, None, False
                    if con is not None:
                        await con.close(timeout=CLOSE_WAIT_S)
        except BaseException as e:
            con, self._con, self._leads = con or self._con, None, False
            if con is not None:
                con.terminate()
            if not isinstance(e, TimeoutError):
                raise

    async def attach(self, scope_id: str, *, start: dict[str, Any] | None = None) -> Run:
        """Lead the run in progress, or start one from ``start``; the generation goes up by one either way. ``start`` is ignored
        when a run is in progress. A store attaches once; a failed attach ends its session, which releases the lock."""
        async with self._io:
            if self._leads:
                raise RuntimeError("this store already leads the run")
            self._closing = False
            con = await self._c()
            try:
                if not await con.fetchval(_LOCK, RUN_LOCK):
                    raise RunRunning("another process leads the store move; wait for it to end, or stop it")
                run = await self._lead(con, scope_id, start)
            except BaseException:
                self._con = self.backend_pid = None
                con.terminate()
                raise
            self._leads = True
            return run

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
        was = int(progress.get("gen", 0))
        progress["gen"] = was + 1
        progress["leader"] = {"host": socket.gethostname(), "pid": os.getpid(), "since": time.time()}
        run = Run(job, progress)
        await self._write(_SAVE, run.job, json.dumps(progress, sort_keys=True), was)
        return run

    async def save(self, run: Run) -> None:
        text = json.dumps(run.progress, sort_keys=True)
        if len(text) > MAX_PROGRESS:
            raise ValueError(f"the run's progress is {len(text)} bytes; the job keeps at most {MAX_PROGRESS}")
        async with self._io:
            await self._write(_SAVE, run.job, text, run.gen)

    async def finish(self, run: Run, status: str) -> None:
        async with self._io:
            await self._write(_FINISH, run.job, status, run.gen)

    async def _write(self, sql: str, job: int, value: str, gen: int) -> None:
        try:
            row = await (await self._c()).fetchrow(sql, RUN_LOCK, job, value, gen)
        except (asyncpg.ConnectionDoesNotExistError, asyncpg.InterfaceError, ConnectionError, OSError) as e:
            raise LeadershipLost("the leader's connection ended") from e
        except asyncpg.AdminShutdownError as e:
            raise LeadershipLost("the leader's session was ended") from e
        if row is None:
            raise LeadershipLost("this session does not lead the run (lock not held or another leader attached)")
        if not row["ok"]:
            raise RunEnded(f"the store move's job {job} is no longer running")

    async def watch(self, *, on_lost: Callable[[], None] = _fail_stop, every: float = 5.0) -> None:
        """Until the lock is gone: then ``on_lost`` (by default the process ends at once, with ``EX_TEMPFAIL``). Returns without it
        once the store is closed: the process let the lock go."""
        while True:
            await asyncio.sleep(every)
            if self._closing:
                return
            try:
                async with asyncio.timeout(max(every, 1.0)):    # a write stalled on the connection counts as lost too
                    async with self._io:
                        held = await (await self._c()).fetchval(_IS_HELD, RUN_LOCK)
            except (asyncpg.PostgresError, asyncpg.InterfaceError, ConnectionError, OSError, TimeoutError, LeadershipLost):
                held = False
            if self._closing:
                return
            if not held:
                on_lost()
                return
