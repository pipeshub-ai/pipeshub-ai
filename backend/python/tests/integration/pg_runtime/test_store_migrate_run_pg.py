"""The store move's run row and its leader, on a migrated database (``PG_TEST_MIGRATE_URL``, the migrate login, direct).

One leader per install: the second process is refused while the first holds the lock, a save from a session that does not hold the
lock is refused even when it names the right row, and a leader whose session ended can save nothing more. A migrate URL through a
real PgBouncer in transaction mode (``PG_TEST_PGBOUNCER``, the binary) is refused before the lock is taken."""
import asyncio
import json
import os
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from app.migrations.store_migrate.run import (
    _FINISH,
    _SAVE,
    KIND,
    RUN_LOCK,
    JobsRunStore,
    LeadershipLost,
    NoRun,
    PooledConnection,
    RunEnded,
    RunMismatch,
    RunRunning,
    asyncpg_url,
)
from tests.support.free_port import free_port
from tests.support.require_service import missing

START = {"mode": "online", "state": "planned"}


@pytest.fixture
def url() -> str:
    if not os.environ.get("PG_TEST_MIGRATE_URL"):
        missing("PG_TEST_MIGRATE_URL is not set")
    return os.environ["PG_TEST_MIGRATE_URL"]


async def _end_runs(url: str) -> None:
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        await con.execute("SELECT platform.job_finish(j.id, 'cancelled') FROM platform.jobs j WHERE j.kind = $1 AND j.status = 'running'", KIND)
    finally:
        await con.close()


@pytest.fixture
async def stores(url: str) -> AsyncIterator[Callable[..., JobsRunStore]]:
    """Run stores on ``url``. Their watchdogs record a lost lock instead of ending the test process; none may fire unless a test
    passes its own ``on_lost``."""
    await _end_runs(url)
    made: list[JobsRunStore] = []
    lost: list[JobsRunStore] = []

    def make(**kw: object) -> JobsRunStore:
        store = JobsRunStore(url, **{"on_lost": lambda: lost.append(store), **kw})  # type: ignore[arg-type]
        made.append(store)
        return store

    yield make
    for s in made:
        await s.close()
    await _end_runs(url)
    assert lost == []


_RUN_LOCK_HOLDERS = ("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted AND objsubid = 1 "
                     "AND ((classid::bigint << 32) | objid::bigint) = $1")


async def _sql_val(url: str, sql: str, *args: object) -> object:
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        return await con.fetchval(sql, *args)
    finally:
        await con.close()


async def _progress(url: str, job: int) -> dict:
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        return json.loads(await con.fetchval("SELECT progress FROM platform.jobs WHERE id = $1", job))
    finally:
        await con.close()


async def test_one_leader_per_install_and_one_running_run(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    assert run.progress["gen"] == 1
    with pytest.raises(RunRunning):
        await stores().attach("install", start=START)
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        with pytest.raises(asyncpg.PostgresError) as e:
            await con.fetchval("SELECT platform.job_start($1)", KIND)
        assert e.value.sqlstate == "55006"
    finally:
        await con.close()


async def test_attaching_again_bumps_the_generation_and_keeps_the_state(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    run.progress["state"] = "following"
    await a.save(run)
    await a.close()
    again = await stores().attach("install")
    assert (again.job, again.progress["gen"], again.progress["state"]) == (run.job, 2, "following")
    assert (await _progress(url, run.job))["gen"] == 2


async def test_without_a_running_run_attach_needs_a_plan(stores) -> None:
    with pytest.raises(NoRun):
        await stores().attach("install")


async def _alive(url: str, pid: int, wait: float = 2.0) -> bool:
    """Whether backend ``pid`` is still there after up to ``wait`` seconds: a closed socket ends its backend a moment later."""
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        for _ in range(int(wait / 0.05)):
            if not await con.fetchval("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = $1)", pid):
                return False
            await asyncio.sleep(0.05)
        return True
    finally:
        await con.close()


async def test_a_run_of_another_scope_is_not_attached_and_the_failed_attach_lets_go(stores, url) -> None:
    a = stores()
    await a.attach("install", start=START)
    await a.close()
    b = stores()
    with pytest.raises(RunMismatch):
        await b.attach("other", start=START)               # it took the lock before it read the run
    assert not await _alive(url, b.backend_pid)            # the failed attach ended its session, and with it the lock
    taken = await stores().attach("install")               # while the failing store is still open
    assert taken.progress["gen"] == 2


async def test_a_store_attaches_once(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    with pytest.raises(RuntimeError, match="attaches once"):
        await a.attach("install")
    assert (await _progress(url, run.job))["gen"] == 1
    await a.save(run)                                      # still the leader


async def test_two_processes_attaching_at_once_get_one_run(stores) -> None:
    got = await asyncio.gather(stores().attach("install", start=START), stores().attach("install", start=START),
                               return_exceptions=True)
    assert sorted(type(g).__name__ for g in got) == ["Run", "RunRunning"]


async def test_an_older_leader_on_the_same_server_session_cannot_roll_the_generation_back(stores, url, monkeypatch) -> None:
    """Should two clients ever share one server session, and so its lock (a pooler that passes the server's key on), the generation
    in the row tells them apart. A pooler that sends its own key is refused at connect (the test below)."""
    a = stores()
    old = await a.attach("install", start=START)
    from app.migrations.store_migrate import run as run_mod

    shared = a._con

    async def same_session(_url: str) -> object:
        return shared

    monkeypatch.setattr(run_mod.asyncpg, "connect", same_session)   # b is handed the session that holds the lock
    b = stores()
    new = await b.attach("install")
    monkeypatch.undo()
    assert new.gen == 2
    old.progress["state"] = "thawing"
    with pytest.raises(LeadershipLost):
        await a.save(old)
    with pytest.raises(LeadershipLost):
        await a.finish(old, "cancelled")
    assert (await _progress(url, old.job))["gen"] == 2
    await b.save(new)


def _server_port(url: str) -> int:
    """The server port ``url`` names, with libpq's default when it names none."""
    return urlsplit(asyncpg_url(url)).port or 5432


@pytest.fixture
def pooled_url(url: str, tmp_path: Path) -> Iterator[str]:
    """``url`` through our own PgBouncer in transaction mode, on a free port, in front of the same server."""
    binary = os.environ.get("PG_TEST_PGBOUNCER")
    if not binary:
        missing("PG_TEST_PGBOUNCER is not set")
    u = urlsplit(asyncpg_url(url))
    port = free_port()
    (tmp_path / "users.txt").write_text(f'"{u.username}" "{u.password or ""}"\n')   # trust: the user must be listed; its password logs in to the server
    (tmp_path / "pgb.ini").write_text(f"""[databases]
* = host={u.hostname} port={_server_port(url)}
[pgbouncer]
listen_addr = 127.0.0.1
listen_port = {port}
unix_socket_dir =
pool_mode = transaction
auth_type = trust
auth_file = {tmp_path}/users.txt
max_prepared_statements = 200
default_pool_size = 2
ignore_startup_parameters = extra_float_digits
logfile = {tmp_path}/pgb.log
""")
    p = subprocess.Popen([binary, str(tmp_path / "pgb.ini")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    break
            assert p.poll() is None, (tmp_path / "pgb.log").read_text()
            time.sleep(0.05)
        yield urlunsplit(u._replace(netloc=f"{u.username}@127.0.0.1:{port}"))
    finally:
        p.kill()
        p.wait(10)


async def test_a_migrate_url_through_a_transaction_pooler_is_refused_before_the_lock(stores, url, pooled_url) -> None:
    """Behind a transaction pooler the session lock would bind a server session, not this process: the run refuses at connect, so
    it takes no lock and writes nothing, and a direct leader can still attach."""
    probe = await asyncpg.connect(pooled_url)
    try:
        assert await probe.fetchval("SELECT pg_backend_pid()") != probe.get_server_pid()     # the bouncer answers with its own key
        assert await probe.fetchval("SELECT current_setting('port')::int") == _server_port(url)   # our server, behind it
    finally:
        await probe.close()
    jobs = "SELECT count(*) FROM platform.jobs WHERE kind = $1"
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        before = await con.fetchval(jobs, KIND)
        with pytest.raises(PooledConnection, match="PG_MIGRATE_URL"):
            await JobsRunStore(pooled_url).attach("install", start=START)
        assert await con.fetchval("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objsubid = 1 "
                                  "AND ((classid::bigint << 32) | objid::bigint) = $1", RUN_LOCK) == 0
        assert await con.fetchval(jobs, KIND) == before
    finally:
        await con.close()
    assert (await stores().attach("install", start=START)).gen == 1


async def test_a_finished_run_takes_no_more_saves(stores) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    await a.finish(run, "done")
    with pytest.raises(RunEnded):
        await a.save(run)


async def test_a_save_from_a_session_without_the_lock_is_refused(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    before = await _progress(url, run.job)
    stale = json.dumps({**run.progress, "state": "thawing"}, sort_keys=True)
    other = await asyncpg.connect(asyncpg_url(url))  # a session that never took the lock: a pooled server connection, another process
    try:
        assert await other.fetchrow(_SAVE, RUN_LOCK, run.job, stale, run.gen) is None
        assert await other.fetchrow(_FINISH, RUN_LOCK, run.job, "cancelled", run.gen) is None
    finally:
        await other.close()
    with pytest.raises(LeadershipLost):                    # a store that never attached refuses before it reaches the server
        await stores().save(run)
    assert await _progress(url, run.job) == before
    run.progress["state"] = "bulk"
    await a.save(run)                        # the leader still saves
    assert (await _progress(url, run.job))["state"] == "bulk"


async def test_a_leader_whose_session_ended_saves_nothing_and_its_watchdog_fires(stores, url) -> None:
    lost = asyncio.Event()
    a = stores(on_lost=lost.set, watch_every=0.05)
    run = await a.attach("install", start=START)
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        assert await con.fetchval("SELECT pg_terminate_backend($1)", a.backend_pid)
    finally:
        await con.close()
    await asyncio.wait_for(lost.wait(), 5)
    run.progress["state"] = "flipped"
    with pytest.raises(LeadershipLost):
        await a.save(run)
    b = stores()
    taken = await b.attach("install")
    assert (taken.job, taken.progress["gen"], taken.progress["state"]) == (run.job, 2, "planned")


async def test_a_leader_that_closes_its_store_stops_its_watchdog_without_a_new_session(stores, url) -> None:
    lost = asyncio.Event()
    a = stores(on_lost=lost.set, watch_every=0.05)
    await a.attach("install", start=START)
    pid = a.backend_pid
    await asyncio.sleep(0.2)                               # the watchdog has checked the lock a few times
    await a.close()
    await asyncio.sleep(0.2)
    assert not lost.is_set() and not await _alive(url, pid)
    assert (await stores().attach("install")).gen == 2      # the lock went with the closed session


async def test_close_behind_a_save_stuck_on_a_row_lock_ends_the_session_and_its_run_lock_at_once(stores, url, monkeypatch) -> None:
    from app.migrations.store_migrate import run as run_mod

    monkeypatch.setattr(run_mod, "CLOSE_WAIT_S", 0.3, raising=False)
    a = stores()
    run = await a.attach("install", start=START)
    pid = a.backend_pid
    blocker = await asyncpg.connect(asyncpg_url(url))
    try:
        tx = blocker.transaction()
        await tx.start()
        await blocker.execute("SELECT 1 FROM platform.jobs WHERE id = $1 FOR UPDATE", run.job)
        saving = asyncio.create_task(a.save(run))
        await asyncio.sleep(0.3)
        assert not saving.done()                           # the save waits on the row lock
        await asyncio.wait_for(a.close(), 3)
        with pytest.raises(LeadershipLost):
            await asyncio.wait_for(saving, 3)
        # The row is still locked: the backend must be gone, and the run's lock with it, without waiting for that lock.
        assert not await _alive(url, pid, wait=3)
        assert await _sql_val(url, _RUN_LOCK_HOLDERS, RUN_LOCK) == 0
        await tx.rollback()
    finally:
        await blocker.close()
    assert (await stores().attach("install")).gen == 2      # the stuck save never committed


async def test_the_migrate_login_sees_its_lock_and_may_lock_the_run_row(stores, url) -> None:
    """Inputs to the document store's hold: it checks the run's generation with the row locked, in the flip's own transaction."""
    a = stores()
    run = await a.attach("install", start=START)
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        async with con.transaction():
            gen = await con.fetchval("SELECT (progress->>'gen')::bigint FROM platform.jobs WHERE id = $1 AND status = 'running' FOR UPDATE", run.job)
        assert gen == 1
        held = await con.fetchval("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted AND objsubid = 1 AND pid = $1 "
                                  "AND ((classid::bigint << 32) | objid::bigint) = $2", a.backend_pid, RUN_LOCK)
        assert held == 1
    finally:
        await con.close()


async def test_the_leader_reads_back_the_row_it_saved(stores) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    run.progress["state"] = "bulk"
    await a.save(run)
    assert {k: (await a.load(run))[k] for k in ("state", "gen")} == {"state": "bulk", "gen": 1}


async def test_finish_ends_the_run(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    await a.finish(run, "done")
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        assert await con.fetchval("SELECT status FROM platform.jobs WHERE id = $1", run.job) == "done"
    finally:
        await con.close()
