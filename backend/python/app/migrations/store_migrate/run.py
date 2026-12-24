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
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

import asyncpg

from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import Callable

KIND = "store_migration"
RUN_LOCK = 0x73746F72_656D6F76      # one leader per install: "storemov"
MAX_PROGRESS = 60_000               # job_checkpoint refuses more than 64 KiB
HISTORY = 50
FAILURES = 10
EX_TEMPFAIL = 75                    # the wrapper resumes a run that ended with this code
CLOSE_WAIT_S = 5.0                  # how long close() waits for the statement in hand, and then for the server to end the session

# A bigint advisory key shows in pg_locks as classid (high half), objid (low half), objsubid 1.
_HELD = ("EXISTS (SELECT 1 FROM pg_catalog.pg_locks l WHERE l.locktype = 'advisory' AND l.pid = pg_backend_pid() AND l.granted "
         "AND l.objsubid = 1 AND ((l.classid::bigint << 32) | l.objid::bigint) = $1)")
_PID = "/* pipeshub:store_migrate.backend */ SELECT pg_backend_pid()"
_LOCK = "/* pipeshub:store_migrate.lock */ SELECT pg_try_advisory_lock($1)"
_IS_HELD = f"/* pipeshub:store_migrate.held */ SELECT {_HELD}"
_LOAD = "/* pipeshub:store_migrate.load */ SELECT j.progress FROM platform.jobs j WHERE j.id = $1"
_RUNNING = ("/* pipeshub:store_migrate.running */ SELECT j.id, j.progress FROM platform.jobs j "
            "WHERE j.kind = $1 AND j.status = 'running' ORDER BY j.id DESC LIMIT 1")
_START = "/* pipeshub:store_migrate.job_start */ SELECT platform.job_start($1)"
# The generation check needs no row lock: only the session holding RUN_LOCK passes _HELD, and a session runs one statement at a time,
# so every save that reaches this check sees the one before it.
_GEN = "EXISTS (SELECT 1 FROM platform.jobs j WHERE j.id = $2 AND COALESCE((j.progress->>'gen')::bigint, 0) = $4)"
_SAVE = f"/* pipeshub:store_migrate.save */ SELECT platform.job_checkpoint($2, $3) AS ok WHERE {_HELD} AND {_GEN}"
_FINISH = f"/* pipeshub:store_migrate.finish */ SELECT platform.job_finish($2, $3) AS ok WHERE {_HELD} AND {_GEN}"
# Ends the leader's backend from a second connection, only while it still holds the run's lock, and waits up to $3 ms for it to go.
_END = ("/* pipeshub:store_migrate.end */ SELECT pg_catalog.pg_terminate_backend(l.pid, $3) FROM pg_catalog.pg_locks l "
        "WHERE l.locktype = 'advisory' AND l.pid = $1 AND l.granted AND l.objsubid = 1 "
        "AND ((l.classid::bigint << 32) | l.objid::bigint) = $2")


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

    async def load(self, run: Run) -> dict[str, Any]: ...     # the run's progress as saved

    async def close(self) -> None: ...


def _fail_stop() -> None:
    try:
        sys.stderr.write(json.dumps({"event": "store_migrate.leadership_lost"}) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):                     # a closed or broken stderr must not keep a lost leader running
        pass
    finally:
        os._exit(EX_TEMPFAIL)


class _State(StrEnum):
    IDLE = "idle"
    CONNECTING = "connecting"
    LEADING = "leading"
    CLOSING = "closing"
    CLOSED = "closed"


class JobsRunStore:
    """The run row in ``platform.jobs``, written only by the process holding ``RUN_LOCK``.

    A store leads once: idle, then connecting (``attach``), leading, closing and closed (``close``, or a failed attach). To attach
    again, make a new store. Each change of state is a check and an assignment with no ``await`` between them, so nothing else on
    the event loop runs between the two; ``close`` changes state at once, never waiting behind a statement. What could outlive the
    store is owned by it before anything waits on it: the connect is a task ``close`` cancels, the connection is the store's from the
    moment it exists, and the watchdog is a task started when the store leads and cancelled and awaited by ``close`` before it ends
    the session. Nothing reconnects.
    """

    def __init__(self, url: str, *, on_lost: Callable[[], None] = _fail_stop, watch_every: float = 5.0) -> None:
        self._url = asyncpg_url(url)
        self._on_lost, self._every = on_lost, watch_every   # the watchdog: on a lost lock, by default the process ends (EX_TEMPFAIL)
        self._state = _State.IDLE
        self._io = asyncio.Lock()          # one statement at a time on the leader's connection (the watchdog shares it)
        self._connecting: asyncio.Future[asyncpg.Connection] | None = None
        self._con: asyncpg.Connection | None = None
        self._watchdog: asyncio.Task[None] | None = None
        self._ending: asyncio.Task[None] | None = None   # a cancelled close's end of the session, kept until it is done
        self.backend_pid: int | None = None

    def _still_attaching(self) -> None:
        if self._state is not _State.CONNECTING:
            raise LeadershipLost("the run store was closed while it attached")

    async def attach(self, scope_id: str, *, start: dict[str, Any] | None = None) -> Run:
        """Lead the run in progress, or start one from ``start``; the generation goes up by one either way. ``start`` is ignored
        when a run is in progress. A failed attach ends its session, which releases the lock, and closes the store."""
        if self._state is not _State.IDLE:
            raise RuntimeError(f"this run store is {self._state}: a store attaches once, so make a new one")
        self._state = _State.CONNECTING
        try:
            async with self._io:
                self._connecting = spawn_in_request(asyncpg.connect(self._url))
                try:
                    self._con = await self._connecting
                finally:
                    self._connecting = None
                self._still_attaching()
                pid = await self._con.fetchval(_PID)
                self._still_attaching()
                # a pooler or proxy answers the startup with its own key, so the PID there is not the backend's
                if pid != self._con.get_server_pid():
                    raise PooledConnection("PG_MIGRATE_URL must be the direct address of the PostgreSQL server: any connection pooler "
                                           "or proxy is refused, because the run's lock is a session lock")
                self.backend_pid = pid
                if not await self._con.fetchval(_LOCK, RUN_LOCK):
                    raise RunRunning("another process leads the store move; wait for it to end, or stop it")
                self._still_attaching()
                run = await self._lead(self._con, scope_id, start)
                self._still_attaching()
                self._state = _State.LEADING
                self._watchdog = spawn_in_request(self._watch(self._con))
                return run
        except BaseException as e:
            closed = self._state is not _State.CONNECTING           # close() came while it attached
            if not closed:
                self._state = _State.CLOSED
            con, self._con = self._con, None
            if con is not None:
                con.terminate()
            task = asyncio.current_task()
            if closed and not isinstance(e, LeadershipLost) and not (task and task.cancelling()):
                raise LeadershipLost("the run store was closed while it attached") from e
            raise

    async def close(self) -> None:
        """Let the run go. The watchdog stops first, then the session ends after the statement in hand. Past ``CLOSE_WAIT_S``, the
        connection is dropped and the backend is ended from a second connection while it still holds the run's lock (a statement
        waiting on a row lock would otherwise keep the backend, and the lock, until that row lock is released); that waits up to
        ``CLOSE_WAIT_S`` more for the backend to go. A cancelled close drops the connection and ends the backend in a task the store
        keeps. If the server cannot be reached, it releases the lock when it notices the dropped connection."""
        if self._state is _State.CLOSED:
            return
        self._state = _State.CLOSING
        if self._connecting is not None:
            self._connecting.cancel()
        watchdog, self._watchdog = self._watchdog, None
        if watchdog is not None:
            watchdog.cancel()
        try:
            async with asyncio.timeout(CLOSE_WAIT_S):
                if watchdog is not None:
                    await asyncio.gather(watchdog, return_exceptions=True)
                async with self._io:
                    if self._con is not None:
                        await self._con.close(timeout=CLOSE_WAIT_S)
                    self._con = None
        except (TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError):   # stuck, or the session already broken
            await self._end()
        except BaseException:
            self._ending = spawn_in_request(self._end())
            raise
        finally:
            self._state = _State.CLOSED

    async def _end(self) -> None:
        """Drop the connection, then end the backend from a second connection, waiting up to ``CLOSE_WAIT_S`` for it to go."""
        con, self._con = self._con, None
        if con is not None:
            con.terminate()
        if self.backend_pid is None:
            return
        killer = None
        try:
            async with asyncio.timeout(CLOSE_WAIT_S):
                killer = await asyncpg.connect(self._url)
                await killer.fetchval(_END, self.backend_pid, RUN_LOCK, int(CLOSE_WAIT_S * 1000))
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
            pass                                # unreachable: the server ends the session when it notices the dropped connection
        finally:
            if killer is not None:
                killer.terminate()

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

    async def load(self, run: Run) -> dict[str, Any]:
        """The run's progress as the row holds it, read on the leader's connection."""
        async with self._io:
            con = self._leader()
            try:
                text = await con.fetchval(_LOAD, run.job)
            except (asyncpg.ConnectionDoesNotExistError, asyncpg.InterfaceError, ConnectionError, OSError) as e:
                raise LeadershipLost("the leader's connection ended") from e
        return json.loads(text) if text else {}

    def _leader(self) -> asyncpg.Connection:
        if self._con is None or self._state not in (_State.CONNECTING, _State.LEADING):
            raise LeadershipLost(f"this run store does not lead the run: it is {self._state}")
        return self._con

    async def _write(self, sql: str, job: int, value: str, gen: int) -> None:
        con = self._leader()
        try:
            row = await con.fetchrow(sql, RUN_LOCK, job, value, gen)
        except (asyncpg.ConnectionDoesNotExistError, asyncpg.InterfaceError, ConnectionError, OSError) as e:
            raise LeadershipLost("the leader's connection ended") from e
        except asyncpg.AdminShutdownError as e:
            raise LeadershipLost("the leader's session was ended") from e
        if row is None:
            raise LeadershipLost("this session does not lead the run (lock not held or another leader attached)")
        if not row["ok"]:
            raise RunEnded(f"the store move's job {job} is no longer running")

    async def _watch(self, con: asyncpg.Connection) -> None:
        """While the store leads: every ``watch_every`` seconds, on its own connection only, check the lock; when it is gone, or a
        statement holds the connection past the check's timeout, call ``on_lost`` once. ``close`` cancels it first."""
        while True:
            await asyncio.sleep(self._every)
            try:
                async with asyncio.timeout(max(self._every, 1.0)):    # a write stalled on the connection counts as lost too
                    async with self._io:
                        held = await con.fetchval(_IS_HELD, RUN_LOCK)
            except (asyncpg.PostgresError, asyncpg.InterfaceError, ConnectionError, OSError, TimeoutError):
                held = False
            if not held:
                self._on_lost()
                return
