"""The run row stays small however long a run goes on, and the run store's lifecycle lets every session go, whenever close comes."""
from __future__ import annotations

import asyncio
import inspect
import json
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.migrations.store_migrate.run import (
    FAILURES,
    HISTORY,
    MAX_PROGRESS,
    JobsRunStore,
    LeadershipLost,
    PooledConnection,
    Run,
    RunMismatch,
    RunStore,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def test_the_run_row_stays_under_4_kib_after_1000_transitions() -> None:
    run = Run(1, {"version": 1, "scope": "install", "mode": "online", "state": "planned", "gen": 7,
                  "leader": {"host": "h" * 64, "pid": 12345, "since": 1.0}})
    for i in range(1000):
        run.note("transition", src="following", dst="verified_pre", at=float(i))
        run.note("failure", state="drained", error="FeedHeldBack", at=float(i))
    assert len(run.progress["history"]) == HISTORY
    assert len(run.progress["failures"]) == FAILURES
    assert run.progress["history"][-1]["at"] == 999.0
    assert len(json.dumps(run.progress)) <= 4096 < MAX_PROGRESS


class _PooledConnection:
    """A connection through a pooler: the server session's PID is not the one in the startup key, though the same session (and its
    PID) comes back for every statement, as an idle transaction pooler reuses its last server connection."""

    def __init__(self) -> None:
        self.sql: list[str] = []
        self.terminated = False

    def get_server_pid(self) -> int:
        return 7                                      # the pooler's own BackendKeyData

    async def fetchval(self, sql: str, *args: object) -> object:
        self.sql.append(sql)
        return 100 if "store_migrate.backend" in sql else True

    async def fetchrow(self, sql: str, *args: object) -> None:
        self.sql.append(sql)

    def terminate(self) -> None:
        self.terminated = True


async def test_a_pooled_migrate_url_is_refused_before_the_lock_and_its_connection_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.migrations.store_migrate import run as run_mod

    con = _PooledConnection()

    async def connect(_url: str) -> _PooledConnection:
        return con

    monkeypatch.setattr(run_mod.asyncpg, "connect", connect)
    store = JobsRunStore("postgresql://pooler/db")
    with pytest.raises(PooledConnection, match="PG_MIGRATE_URL"):
        await store.attach("install", start={"mode": "online", "state": "planned"})
    assert con.terminated and store._con is None
    assert not [s for s in con.sql if "store_migrate.backend" not in s], con.sql   # no lock taken, nothing read or written


def test_the_jobs_store_implements_the_run_store_port() -> None:
    for name in ("attach", "save", "finish", "load", "close"):
        assert inspect.signature(getattr(JobsRunStore, name)) == inspect.signature(getattr(RunStore, name)), name


class _Server:
    """A fake PostgreSQL for the run store. A session lock goes with its backend; a backend notices its client is gone at once when
    idle, but not while a statement of it waits on the server (as on a row lock) until that backend is ended. ``at`` runs a callable
    at a numbered yield point (every connect, statement and close yields once), and ``stuck`` holds the statements at those points
    on the server."""

    def __init__(self) -> None:
        self.holder: int | None = None
        self.cons: list[_Con] = []
        self.points = 0
        self.at: dict[int, Callable[[], None]] = {}
        self.stuck: set[int] = set()
        self.on_stuck: Callable[[], None] = lambda: None
        self.scope = "install"
        self.lost: list[int] = []

    async def point(self) -> None:
        self.points += 1
        fire = self.at.pop(self.points, None)
        if fire is not None:
            fire()
        await asyncio.sleep(0)

    async def connect(self, _url: str) -> "_Con":
        await self.point()
        self.cons.append(_Con(self))
        return self.cons[-1]


class _Con:
    def __init__(self, server: _Server) -> None:
        self.s, self.pid = server, 100 + len(server.cons)
        self.client_open, self.backend_alive, self.busy = True, True, False
        self.wake: asyncio.Event | None = None

    def get_server_pid(self) -> int:
        return self.pid

    def _check(self) -> None:
        if not self.client_open or not self.backend_alive:
            raise asyncpg.InterfaceError("connection is closed")

    async def _stmt(self) -> None:
        self._check()
        await self.s.point()
        if self.s.points in self.s.stuck:
            self.busy, self.wake = True, asyncio.Event()
            self.s.on_stuck()
            await self.wake.wait()
        self._check()

    def end_backend(self) -> None:
        self.backend_alive, self.busy = False, False
        if self.s.holder == self.pid:
            self.s.holder = None
        if self.wake is not None:
            self.wake.set()

    async def fetchval(self, sql: str, *args: object) -> object:
        await self._stmt()
        if "store_migrate.backend" in sql:
            return self.pid
        if "store_migrate.lock" in sql:
            if self.s.holder in (None, self.pid):
                self.s.holder = self.pid
                return True
            return False
        if "store_migrate.held" in sql:
            return self.s.holder == self.pid
        if "job_start" in sql:
            return 11
        if "store_migrate.load" in sql:
            return json.dumps({"gen": 1})
        if "store_migrate.end" in sql:
            target = next(c for c in self.s.cons if c.pid == args[0])
            if self.s.holder != target.pid:
                return None
            target.end_backend()
            return True
        raise AssertionError(sql)

    async def fetchrow(self, sql: str, *args: object) -> object:
        await self._stmt()
        if "store_migrate.running" in sql:
            return None if self.s.scope == "install" else {"id": 3, "progress": json.dumps({"scope": self.s.scope, "gen": 1})}
        return {"ok": True} if self.s.holder == self.pid else None

    async def close(self, timeout: float | None = None) -> None:
        self._check()
        await self.s.point()
        self.client_open = False
        self.end_backend()

    def terminate(self) -> None:
        self.client_open = False
        if self.wake is not None:
            self.wake.set()                               # the client's statement fails at once
        if not self.busy:
            self.end_backend()                            # an idle backend sees its client go; a busy one runs on


START = {"mode": "online", "state": "planned"}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    from app.migrations.store_migrate import run as run_mod

    s = _Server()
    monkeypatch.setattr(run_mod.asyncpg, "connect", s.connect)
    monkeypatch.setattr(run_mod, "CLOSE_WAIT_S", 0.2)
    return s


def _store(server: _Server, every: float = 1000.0) -> JobsRunStore:
    return JobsRunStore("postgresql://db/db", on_lost=lambda: server.lost.append(1), watch_every=every)


def _all_let_go(server: _Server) -> bool:
    return server.holder is None and all(not c.client_open for c in server.cons)


async def test_the_watchdog_fires_once_while_a_stalled_write_holds_the_connection(server: _Server) -> None:
    store = _store(server, every=0.05)
    run = await store.attach("install", start=START)
    server.stuck.add(server.points + 1)                 # the next statement, the save, waits on the server
    saving = asyncio.ensure_future(store.save(run))
    for _ in range(100):
        if server.lost:
            break
        await asyncio.sleep(0.05)
    assert server.lost == [1]
    await store.close()
    with pytest.raises(LeadershipLost):
        await saving
    assert _all_let_go(server)


async def test_the_watchdog_fires_when_the_session_is_ended_from_outside(server: _Server) -> None:
    store = _store(server, every=0.01)
    await store.attach("install", start=START)
    server.cons[0].end_backend()
    for _ in range(100):
        if server.lost:
            break
        await asyncio.sleep(0.01)
    assert server.lost == [1] and len(server.cons) == 1   # the watchdog never reconnects
    await store.close()


async def test_close_stops_the_watchdog_without_a_new_connection_or_a_lost_leader(server: _Server) -> None:
    store = _store(server, every=0.001)
    await store.attach("install", start=START)
    await asyncio.sleep(0.05)                           # the watchdog has checked the lock a few times
    await store.close()
    await asyncio.sleep(0.05)
    assert server.lost == [] and len(server.cons) == 1 and _all_let_go(server)


async def test_a_store_attaches_once_and_a_failed_attach_starts_no_watchdog(server: _Server) -> None:
    store = _store(server, every=0.001)
    await store.attach("install", start=START)
    await store.close()
    with pytest.raises(RuntimeError, match="attaches once"):
        await store.attach("install")
    server.scope = "other"
    failing = _store(server, every=0.001)
    with pytest.raises(RunMismatch):
        await failing.attach("install", start=START)
    await asyncio.sleep(0.05)
    assert server.lost == [] and len(server.cons) == 2 and _all_let_go(server)
    with pytest.raises(RuntimeError, match="attaches once"):
        await failing.attach("install", start=START)


@pytest.mark.parametrize("when", ["connecting", "first_statement"])
async def test_close_while_attach_connects_or_waits_on_its_first_statement_ends_that_connection(server: _Server, when: str) -> None:
    store = _store(server)
    if when == "connecting":
        server.at[1] = lambda: closing.append(asyncio.ensure_future(store.close()))
    else:
        server.stuck.add(2)                             # the backend-PID query waits on the server
        server.on_stuck = lambda: closing.append(asyncio.ensure_future(store.close()))
    closing: list[asyncio.Future[None]] = []
    with pytest.raises(LeadershipLost, match="closed while it attached"):
        await asyncio.wait_for(store.attach("install", start=START), 3)
    await asyncio.wait_for(closing[0], 3)
    assert server.lost == [] and _all_let_go(server)


async def test_close_behind_a_save_stuck_on_the_server_ends_its_backend_and_the_run_lock(server: _Server) -> None:
    store = _store(server)
    run = await store.attach("install", start=START)
    server.stuck.add(server.points + 1)
    saving = asyncio.ensure_future(store.save(run))
    await asyncio.sleep(0.01)
    await asyncio.wait_for(store.close(), 3)
    with pytest.raises(LeadershipLost):
        await saving
    leader = server.cons[0]
    assert not leader.backend_alive and server.holder is None and _all_let_go(server)


async def test_a_cancelled_close_drops_the_connection_and_still_ends_the_backend(server: _Server) -> None:
    store = _store(server)
    run = await store.attach("install", start=START)
    server.stuck.add(server.points + 1)
    saving = asyncio.ensure_future(store.save(run))
    await asyncio.sleep(0.01)
    closing = asyncio.ensure_future(store.close())
    await asyncio.sleep(0.01)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert not server.cons[0].client_open               # dropped at once
    assert store._ending is not None
    await asyncio.wait_for(store._ending, 3)
    with pytest.raises(LeadershipLost):
        await saving
    assert server.holder is None and _all_let_go(server)


async def _interleaved(server: _Server, k: int, *, how: str, every: float, scope: str = "install", stuck: bool = False) -> str:
    """One leader's life (attach, two saves, finish) with ``close`` coming at the k-th yield point, or a statement stuck there."""
    server.scope = scope
    store = _store(server, every)
    closes: list[asyncio.Future[None]] = []

    def close() -> None:
        closes.append(asyncio.ensure_future(store.close()))
        if how == "twice":
            closes.append(asyncio.ensure_future(store.close()))
        if how == "cancelled":
            asyncio.get_running_loop().call_soon(closes[0].cancel)
    if stuck:
        server.stuck.add(k)
        server.on_stuck = close
    else:
        server.at[k] = close

    async def leader() -> None:
        run = await store.attach("install", start=START)
        await store.save(run)
        await store.save(run)
        await store.finish(run, "done")
    result = (await asyncio.gather(asyncio.wait_for(leader(), 5), return_exceptions=True))[0]
    if not closes:
        close()
    await asyncio.wait_for(asyncio.gather(*closes, return_exceptions=True), 5)
    if store._ending is not None:
        await asyncio.wait_for(store._ending, 5)
    problems = []
    if server.lost:
        problems.append("the watchdog fired")
    if not _all_let_go(server):
        problems.append(f"left the lock with {server.holder} or a connection open")
    if result is not None and not isinstance(result, (LeadershipLost, RunMismatch)):
        problems.append(f"the leader saw {result!r}")
    with pytest.raises(LeadershipLost):
        await store.save(Run(11, {"gen": 1}))
    with pytest.raises(RuntimeError, match="attaches once"):
        await store.attach("install")
    nxt = _store(server)
    server.scope = "install"
    if scope == "install" and not stuck:
        await nxt.attach("install", start=START)         # the next leader takes the run
        await nxt.close()
    return "; ".join(problems)


@pytest.mark.parametrize("stuck", [False, True])
@pytest.mark.parametrize("scope", ["install", "other"])
@pytest.mark.parametrize("every", [0.0, 1000.0])
@pytest.mark.parametrize("how", ["once", "twice", "cancelled"])
async def test_close_at_every_yield_point_of_a_leaders_life_lets_everything_go(monkeypatch: pytest.MonkeyPatch, how: str,
                                                                               every: float, scope: str, stuck: bool) -> None:
    """Attach, saves, finish and the watchdog interleaved with close() at each yield point in turn (or with the statement there
    stuck on the server): the watchdog never fires, no connection stays open, the run's lock is released, the store refuses
    anything more, and the next leader can attach."""
    from app.migrations.store_migrate import run as run_mod

    monkeypatch.setattr(run_mod, "CLOSE_WAIT_S", 0.05)
    bad = []
    for k in range(1, 40):
        server = _Server()
        monkeypatch.setattr(run_mod.asyncpg, "connect", server.connect)
        problem = await _interleaved(server, k, how=how, every=every, scope=scope, stuck=stuck)
        if problem:
            bad.append(f"point {k}: {problem}")
    assert bad == []


def test_the_fail_stop_exits_even_when_stderr_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.migrations.store_migrate import run as run_mod

    class _Closed:
        def write(self, _s: str) -> int:
            raise BrokenPipeError

        def flush(self) -> None:
            raise BrokenPipeError

    codes: list[int] = []
    monkeypatch.setattr(run_mod.sys, "stderr", _Closed())
    monkeypatch.setattr(run_mod.os, "_exit", codes.append)
    run_mod._fail_stop()
    assert codes == [run_mod.EX_TEMPFAIL]
