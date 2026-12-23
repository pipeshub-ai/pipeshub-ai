"""The store move's run row and its leader, on a migrated database (``PG_TEST_MIGRATE_URL``, the migrate login, direct).

One leader per install: the second process is refused while the first holds the lock, a save from a session that does not hold the
lock is refused even when it names the right row, and a leader whose session ended can save nothing more."""
import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable

import asyncpg
import pytest

from app.migrations.store_migrate.run import (
    KIND,
    RUN_LOCK,
    JobsRunStore,
    LeadershipLost,
    NoRun,
    RunEnded,
    RunMismatch,
    RunRunning,
    asyncpg_url,
)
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
async def stores(url: str) -> AsyncIterator[Callable[[], JobsRunStore]]:
    await _end_runs(url)
    made: list[JobsRunStore] = []

    def make() -> JobsRunStore:
        made.append(JobsRunStore(url))
        return made[-1]

    yield make
    for s in made:
        await s.close()
    await _end_runs(url)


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
    await b._c()
    pid = b.backend_pid
    with pytest.raises(RunMismatch):
        await b.attach("other", start=START)
    assert not await _alive(url, pid)                      # the failed attach ended its session, and with it the lock
    taken = await stores().attach("install")               # while the failing store is still open
    assert taken.progress["gen"] == 2


async def test_a_store_attaches_once(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    with pytest.raises(RuntimeError, match="already leads"):
        await a.attach("install")
    assert (await _progress(url, run.job))["gen"] == 1
    await a.save(run)                                      # still the leader


async def test_two_processes_attaching_at_once_get_one_run(stores) -> None:
    got = await asyncio.gather(stores().attach("install", start=START), stores().attach("install", start=START),
                               return_exceptions=True)
    assert sorted(type(g).__name__ for g in got) == ["Run", "RunRunning"]


async def test_an_older_leader_on_the_same_server_session_cannot_roll_the_generation_back(stores, url) -> None:
    """A transaction pooler can hand one server session, and so its lock, to two clients: the generation in the row tells them apart."""
    a = stores()
    old = await a.attach("install", start=START)
    b = stores()
    b._con, b.backend_pid = a._con, a.backend_pid          # the pooler gives b the session that holds the lock
    try:
        new = await b.attach("install")
        assert new.gen == 2
        old.progress["state"] = "thawing"
        with pytest.raises(LeadershipLost):
            await a.save(old)
        with pytest.raises(LeadershipLost):
            await a.finish(old, "cancelled")
        assert (await _progress(url, old.job))["gen"] == 2
        await b.save(new)
    finally:
        b._con = None                                      # a closes the shared connection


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
    stale = {**run.progress, "state": "thawing"}
    other = stores()                         # a session that never took the lock: a pooled server connection, another process
    with pytest.raises(LeadershipLost):
        await other.save(type(run)(run.job, stale))
    with pytest.raises(LeadershipLost):
        await other.finish(type(run)(run.job, stale), "cancelled")
    assert await _progress(url, run.job) == before
    run.progress["state"] = "bulk"
    await a.save(run)                        # the leader still saves
    assert (await _progress(url, run.job))["state"] == "bulk"


async def test_a_leader_whose_session_ended_saves_nothing_and_its_watchdog_fires(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    lost = asyncio.Event()
    watch = asyncio.create_task(a.watch(on_lost=lost.set, every=0.05))
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        assert await con.fetchval("SELECT pg_terminate_backend($1)", a.backend_pid)
    finally:
        await con.close()
    await asyncio.wait_for(lost.wait(), 5)
    await watch
    run.progress["state"] = "flipped"
    with pytest.raises(LeadershipLost):
        await a.save(run)
    b = stores()
    taken = await b.attach("install")
    assert (taken.job, taken.progress["gen"], taken.progress["state"]) == (run.job, 2, "planned")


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


async def test_finish_ends_the_run(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=START)
    await a.finish(run, "done")
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        assert await con.fetchval("SELECT status FROM platform.jobs WHERE id = $1", run.job) == "done"
    finally:
        await con.close()
