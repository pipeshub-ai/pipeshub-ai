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
    """A connection whose statements land on another server session each time, as through a transaction pooler."""

    def __init__(self) -> None:
        self.pid, self.terminated = 100, False

    async def fetchval(self, sql: str, *args: object) -> object:
        if "store_migrate.backend" in sql:
            self.pid += 1
            return self.pid
        return True                                   # the lock was granted, on whichever session that was

    def terminate(self) -> None:
        self.terminated = True


async def test_a_pooled_migrate_url_is_refused_and_its_connection_dropped() -> None:
    store = JobsRunStore("postgresql://pooler/db")
    con = store._con = _PooledConnection()
    store.backend_pid = con.pid
    with pytest.raises(PooledConnection):
        await store.attach("install", start={"mode": "online", "state": "planned"})
    assert con.terminated and store._con is None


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
