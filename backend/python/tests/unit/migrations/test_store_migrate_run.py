"""The run row stays small however long a run goes on, so a save never reaches the job's progress limit."""
import inspect
import json

import pytest

from app.migrations.store_migrate.run import (
    FAILURES,
    HISTORY,
    MAX_PROGRESS,
    JobsRunStore,
    PooledConnection,
    Run,
    RunStore,
)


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
    for name in ("attach", "save", "finish", "close"):
        assert inspect.signature(getattr(JobsRunStore, name)) == inspect.signature(getattr(RunStore, name)), name


async def test_the_watchdog_fires_while_a_stalled_write_holds_the_connection() -> None:
    import asyncio

    store = JobsRunStore("postgresql://db/db")
    store._con = _PooledConnection()
    lost = asyncio.Event()
    await store._io.acquire()                         # a save that never returns keeps the connection
    try:
        await asyncio.wait_for(store.watch(on_lost=lost.set, every=0.05), timeout=3)
    finally:
        store._io.release()
    assert lost.is_set()


class _Leader:
    """A direct connection to the server: the session holds the run's lock until it is closed."""

    def __init__(self, holds: bool = True) -> None:
        self.holds, self.closed, self.terminated = holds, False, False

    def get_server_pid(self) -> int:
        return 100

    async def fetchval(self, sql: str, *args: object) -> object:
        return 100 if "store_migrate.backend" in sql else self.holds and not self.closed

    async def close(self, timeout: float | None = None) -> None:
        self.closed = True

    def terminate(self) -> None:
        self.terminated = True


async def test_close_ends_the_watchdog_without_a_new_connection_or_a_lost_leader(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.migrations.store_migrate import run as run_mod

    connected: list[_Leader] = []

    async def connect(_url: str) -> _Leader:
        connected.append(_Leader(holds=False))              # a new session holds no lock
        return connected[-1]

    monkeypatch.setattr(run_mod.asyncpg, "connect", connect)
    store = JobsRunStore("postgresql://db/db")
    store._con = _Leader()
    lost: list[bool] = []
    watch = asyncio.create_task(store.watch(on_lost=lambda: lost.append(True), every=0.01))
    await asyncio.sleep(0.05)
    await store.close()
    await asyncio.wait_for(watch, timeout=3)
    assert lost == [] and connected == [] and store._con is None


async def test_close_during_the_watchdogs_connect_drops_that_connection_and_loses_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.migrations.store_migrate import run as run_mod

    connecting, go = asyncio.Event(), asyncio.Event()
    connected: list[_Leader] = []

    async def connect(_url: str) -> _Leader:
        connecting.set()
        await go.wait()
        connected.append(_Leader(holds=False))
        return connected[-1]

    monkeypatch.setattr(run_mod.asyncpg, "connect", connect)
    store = JobsRunStore("postgresql://db/db")
    lost: list[bool] = []
    watch = asyncio.create_task(store.watch(on_lost=lambda: lost.append(True), every=0.01))
    await asyncio.wait_for(connecting.wait(), timeout=3)
    closing = asyncio.create_task(store.close())
    await asyncio.sleep(0.01)
    go.set()
    await asyncio.wait_for(asyncio.gather(closing, watch), timeout=3)
    assert lost == [] and store._con is None and all(c.terminated or c.closed for c in connected)


async def test_close_during_attach_leaves_the_store_free_to_attach_again(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.migrations.store_migrate import run as run_mod

    reading, go = asyncio.Event(), asyncio.Event()

    class _Attaching(_Leader):
        async def fetchval(self, sql: str, *args: object) -> object:
            return 11 if "job_start" in sql else await super().fetchval(sql)

        async def fetchrow(self, sql: str, *args: object) -> object:
            if "store_migrate.running" in sql:
                reading.set()
                await go.wait()
                return None
            return {"ok": True}

    con = _Attaching()

    async def connect(_url: str) -> _Leader:
        return con

    monkeypatch.setattr(run_mod.asyncpg, "connect", connect)
    store = JobsRunStore("postgresql://db/db")
    attaching = asyncio.create_task(store.attach("install", start={"mode": "online", "state": "planned"}))
    await asyncio.wait_for(reading.wait(), 3)
    closing = asyncio.create_task(store.close())
    await asyncio.sleep(0.01)
    go.set()
    await asyncio.wait_for(asyncio.gather(attaching, closing), 3)
    assert store._leads is False and store._con is None and con.closed


async def test_close_behind_a_statement_that_never_returns_ends_the_session_anyway(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.migrations.store_migrate import run as run_mod

    monkeypatch.setattr(run_mod, "CLOSE_WAIT_S", 0.1, raising=False)
    store = JobsRunStore("postgresql://db/db")
    store._con = con = _Leader()
    await store._io.acquire()                         # a save whose statement never returns
    try:
        await asyncio.wait_for(store.close(), timeout=3)
    finally:
        store._io.release()
    assert con.terminated and store._con is None and store._leads is False


async def test_a_cancelled_close_still_ends_the_session() -> None:
    import asyncio

    store = JobsRunStore("postgresql://db/db")
    store._con = con = _Leader()
    await store._io.acquire()
    try:
        closing = asyncio.create_task(store.close())
        await asyncio.sleep(0.02)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
    finally:
        store._io.release()
    assert con.terminated and store._con is None


async def test_a_failed_attach_after_close_leaves_no_watchdog_to_fire(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.migrations.store_migrate import run as run_mod

    class _OtherScope(_Leader):
        """A server where another scope's run is in progress; a new session takes the lock but the watchdog finds none."""

        async def fetchval(self, sql: str, *args: object) -> object:
            return 100 if "store_migrate.backend" in sql else "store_migrate.lock" in sql

        async def fetchrow(self, sql: str, *args: object) -> object:
            return {"id": 3, "progress": json.dumps({"scope": "other", "gen": 1})}

    async def connect(_url: str) -> _Leader:
        return _OtherScope()

    monkeypatch.setattr(run_mod.asyncpg, "connect", connect)
    store = JobsRunStore("postgresql://db/db")
    store._con = _Leader()
    lost: list[bool] = []
    watch = asyncio.create_task(store.watch(on_lost=lambda: lost.append(True), every=0.01))
    await store.close()
    with pytest.raises(Exception):  # noqa: B017 - refused, by scope today or as a second attach once a store attaches once
        await store.attach("install")
    await asyncio.sleep(0.1)
    watch.cancel()
    assert lost == []


async def test_close_while_attach_waits_on_its_first_statement_ends_that_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.migrations.store_migrate import run as run_mod

    asked, go = asyncio.Event(), asyncio.Event()

    class _Slow(_Leader):
        async def fetchval(self, sql: str, *args: object) -> object:
            if "store_migrate.backend" in sql:
                asked.set()
                await go.wait()
            return 11 if "job_start" in sql else await super().fetchval(sql)

        async def fetchrow(self, sql: str, *args: object) -> object:
            return None if "store_migrate.running" in sql else {"ok": True}

    con = _Slow()

    async def connect(_url: str) -> _Leader:
        return con

    monkeypatch.setattr(run_mod.asyncpg, "connect", connect)
    monkeypatch.setattr(run_mod, "CLOSE_WAIT_S", 0.1, raising=False)
    store = JobsRunStore("postgresql://db/db")
    attaching = asyncio.create_task(store.attach("install", start={"mode": "online", "state": "planned"}))
    await asyncio.wait_for(asked.wait(), 3)
    await asyncio.wait_for(store.close(), 3)
    go.set()
    with pytest.raises(run_mod.LeadershipLost):
        await asyncio.wait_for(attaching, 3)
    assert con.terminated or con.closed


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
