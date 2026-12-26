"""The deployment profile's graph store against a migrated PostgreSQL: the operator declares it (no epoch change) and switches it
with the epoch (platform_0028), the services read it, a process configured for another store refuses to start, and a process
started before a switch cannot open a database after it.

Needs ``PG_RUNTIME_TEST_URL`` (a service login) and ``PG_TEST_MIGRATE_URL`` (the migrate login), as ``scripts/prepare_pg_test_db.sh``
prints them. Each test puts the profile back as it found it.
"""

from __future__ import annotations

import asyncio
import os
import threading
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import asyncpg
import pytest

from app.core.db import (
    ConnectionLost,
    DbConfig,
    KernelDB,
    ProfileEpochMismatch,
    PrologueFailed,
    uow,
)
from app.core.db.shared import acquire_db, release_db
from app.core.org_context import OrgContext, bind
from app.services.graph_db.graph_db_provider_factory import (
    GraphDBProviderFactory,
    check_profile_graph_store,
)
from tests.integration.pg_runtime.conftest import SERVICE, URL
from tests.support.require_service import missing

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
ORG = "a1b2c3d4e5f6a7b8c9d0e1f2"
MIGRATE_URL = os.environ.get("PG_TEST_MIGRATE_URL", "").replace("postgresql+psycopg://", "postgresql://")


@pytest.fixture
async def owner() -> AsyncIterator[asyncpg.Connection]:
    """The migrate login (it acts as the owner role, as the store move does); the profile row is restored afterwards."""
    if not (URL and MIGRATE_URL):
        missing("PG_RUNTIME_TEST_URL and PG_TEST_MIGRATE_URL are not set")
    con = await asyncpg.connect(MIGRATE_URL)
    before = await con.fetchrow("SELECT epoch, profile FROM platform.deployment_profile")
    try:
        yield con
    finally:
        await con.execute("UPDATE platform.deployment_profile SET epoch = $1, profile = $2", before["epoch"], before["profile"])
        await con.close()


@pytest.fixture
async def started() -> AsyncIterator[Callable[[], Awaitable[KernelDB]]]:
    dbs: list[KernelDB] = []

    async def build() -> KernelDB:
        db = KernelDB(DbConfig(service=SERVICE, dsn=URL, pooler="none"))
        await db.start()
        dbs.append(db)
        return db

    yield build
    for db in dbs:
        await db.close()


@pytest.fixture
def service_env(monkeypatch) -> None:
    monkeypatch.setenv("PG_CORE_URL", URL)
    monkeypatch.setenv("PG_POOLER", "none")
    monkeypatch.setenv("PG_RUNTIME_SERVICE", SERVICE)


async def epoch(con: asyncpg.Connection) -> int:
    return await con.fetchval("SELECT epoch FROM platform.deployment_profile")


async def switch(con: asyncpg.Connection, at: int, backend: str = "postgres", *, lock_timeout: str = "5s") -> int:
    async with con.transaction():
        await con.execute(f"SET LOCAL lock_timeout = '{lock_timeout}'")
        return await con.fetchval("SELECT platform.switch_profile_store($1, 'graph', $2)", at, backend)


async def write(db: KernelDB, hold: asyncio.Event | None = None, entered: asyncio.Event | None = None) -> None:
    """One write unit of work (its prologue asserts the epoch the process started with), held open until ``hold`` is set."""
    async def body(tx) -> None:
        await tx.fetchval("/* pipeshub:test.write */ SELECT 1")
        if entered:
            entered.set()
        if hold:
            await hold.wait()

    with bind(OrgContext(ORG, None, "job", "job:test", "t")):
        await db.run(body, write=True)


async def until_switch_waits(con: asyncpg.Connection) -> None:
    async def waiting() -> bool:
        return await con.fetchval("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND classid = 7341 AND objid = 1 "
                                  "AND objsubid = 2 AND mode = 'ExclusiveLock' AND NOT granted)")
    for _ in range(200):
        if await waiting():
            return
        await asyncio.sleep(0.05)
    pytest.fail("the switch never queued behind the write unit")


async def test_a_write_unit_of_a_process_started_before_the_switch_is_refused_after_it(owner, started) -> None:
    # regression guard: the epoch fence itself is kernel_0020's; this pins that the switch is what moves it
    old = await started()
    n = await epoch(owner)
    assert await switch(owner, n) == n + 1
    with pytest.raises(ProfileEpochMismatch):
        await write(old)
    uow._boot_epoch.clear()                                        # a restart: the process pins the epoch it starts at
    await write(await started())


async def test_a_database_opened_after_the_switch_in_a_process_that_checked_before_it_is_refused(owner, started, service_env) -> None:
    # check, then switch, then the process opens its database: it must not start at the new epoch
    await owner.execute("UPDATE platform.deployment_profile SET profile = profile - 'stores'")
    n = await epoch(owner)
    await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", n)
    await check_profile_graph_store("neo4j")
    assert await switch(owner, n) == n + 1
    with pytest.raises(ProfileEpochMismatch, match="restart it"):
        await started()
    with pytest.raises(ProfileEpochMismatch):
        await check_profile_graph_store("postgres")


async def test_a_database_another_loop_opens_after_the_switch_is_refused(owner) -> None:
    # a worker thread's loop gets a database of its own (acquire_db is keyed per loop): it must not pin the new epoch
    cfg = DbConfig(service=SERVICE, dsn=URL, pooler="none")
    await acquire_db(cfg)
    seen: list[BaseException] = []
    try:
        n = await epoch(owner)
        assert await switch(owner, n) == n + 1

        def worker() -> None:
            async def go() -> None:
                try:
                    await acquire_db(cfg)
                except ProfileEpochMismatch as e:
                    seen.append(e)
                else:
                    await release_db(cfg)
            asyncio.run(go())

        t = threading.Thread(target=worker)
        t.start()
        t.join()
    finally:                                           # the shared database must not outlive a failed assertion
        await release_db(cfg)
    assert len(seen) == 1


async def test_the_switch_waits_for_a_write_unit_in_flight_and_new_ones_are_refused_meanwhile(owner, started) -> None:
    db = await started()
    n = await epoch(owner)
    hold, entered = asyncio.Event(), asyncio.Event()
    in_flight = asyncio.create_task(write(db, hold, entered))
    switching: asyncio.Task[int] | None = None
    try:
        await entered.wait()
        switching = asyncio.create_task(switch(owner, n, lock_timeout="20s"))
        watcher = await asyncpg.connect(MIGRATE_URL)
        try:
            await until_switch_waits(watcher)
        finally:
            await watcher.close()
        # a new unit's try-shared request does not jump the queued exclusive one: refused, not admitted (17 and 18)
        with pytest.raises(PrologueFailed, match="being switched"):
            await write(db)
        assert not switching.done()
        hold.set()
        await in_flight                                # the unit in flight commits; only then does the switch move the epoch
        assert await switching == n + 1
        with pytest.raises(ProfileEpochMismatch):
            await write(db)
    finally:                                           # a failed assertion must not leave the switch or the writer open
        if switching is not None:
            switching.cancel()
            await asyncio.gather(switching, return_exceptions=True)
        hold.set()
        await asyncio.gather(in_flight, return_exceptions=True)


async def test_the_switch_times_out_behind_a_long_write_unit_and_a_retry_succeeds(owner, started) -> None:
    db = await started()
    n = await epoch(owner)
    hold, entered = asyncio.Event(), asyncio.Event()
    in_flight = asyncio.create_task(write(db, hold, entered))
    try:
        await entered.wait()
        with pytest.raises(asyncpg.LockNotAvailableError):
            await switch(owner, n, lock_timeout="200ms")
        assert await epoch(owner) == n
        hold.set()
        await in_flight
    finally:
        hold.set()
        await asyncio.gather(in_flight, return_exceptions=True)
    assert await switch(owner, n) == n + 1


async def test_the_switch_refuses_to_run_without_a_lock_timeout(owner) -> None:
    n = await epoch(owner)
    with pytest.raises(asyncpg.InvalidParameterValueError, match="lock_timeout"):
        await switch(owner, n, lock_timeout="0")
    assert await epoch(owner) == n


async def test_declare_and_switch_compare_and_set_the_epoch_and_a_repeated_switch_changes_nothing(owner) -> None:
    n = await epoch(owner)
    assert await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", n) == n
    assert await epoch(owner) == n
    assert await switch(owner, n) == n + 1
    assert await switch(owner, n) == n + 1                         # the same switch again: already done, no second bump
    assert await epoch(owner) == n + 1
    with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
        await switch(owner, n, "arangodb")                         # a stale epoch for another store
    with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
        await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", n)
    assert await owner.fetchval("SELECT profile -> 'stores' ->> 'graph' FROM platform.deployment_profile") == "postgres"


async def test_declare_does_not_change_a_store_already_declared_only_a_switch_does(owner) -> None:
    await owner.execute("UPDATE platform.deployment_profile SET profile = profile - 'stores'")
    n = await epoch(owner)
    assert await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", n) == n
    assert await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", n) == n   # the same store again
    with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError, match="another store is declared"):
        await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'postgres')", n)
    assert await owner.fetchval("SELECT profile -> 'stores' ->> 'graph' FROM platform.deployment_profile") == "neo4j"
    assert await epoch(owner) == n


async def test_a_repeated_switch_answers_without_waiting_for_the_barrier(owner) -> None:
    n = await epoch(owner)
    assert await switch(owner, n) == n + 1
    holder = await asyncpg.connect(URL)
    await holder.execute("BEGIN; SELECT pg_advisory_xact_lock_shared(7341, 1)")   # a write unit in flight
    try:
        assert await switch(owner, n, lock_timeout="300ms") == n + 1
    finally:
        await holder.execute("ROLLBACK")
        await holder.close()


async def test_a_repeat_that_waited_behind_the_same_switch_answers_its_epoch_without_a_write(owner) -> None:
    # the repeat passed its early check before the first switch committed, so it queues on the barrier; once it has the barrier
    # its next statement (READ COMMITTED, a VOLATILE function) sees the commit, so it answers n + 1 instead of "the epoch has moved"
    n = await epoch(owner)
    first = await asyncpg.connect(MIGRATE_URL)
    repeat: asyncio.Task[int] | None = None
    try:
        tx = first.transaction()
        await tx.start()
        await first.execute("SET LOCAL lock_timeout = '5s'")
        assert await first.fetchval("SELECT platform.switch_profile_store($1, 'graph', 'postgres')", n) == n + 1
        repeat = asyncio.create_task(switch(owner, n))
        await until_switch_waits(first)
        await tx.commit()
        written = await first.fetchval("SELECT xmin::text FROM platform.deployment_profile")
        assert await repeat == n + 1
        assert await epoch(owner) == n + 1
        assert await first.fetchval("SELECT xmin::text FROM platform.deployment_profile") == written   # the repeat wrote nothing
    finally:
        if repeat is not None:
            repeat.cancel()
            await asyncio.gather(repeat, return_exceptions=True)
        await first.close()


async def test_declare_and_switch_keep_the_rest_of_the_profile(owner) -> None:
    await owner.execute("""UPDATE platform.deployment_profile SET profile = '{"managed": true, "stores": {"other": "x"}}'""")
    n = await epoch(owner)
    await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", n)
    await switch(owner, n)
    profile = await owner.fetchval("SELECT profile::text FROM platform.deployment_profile")
    assert profile == '{"stores": {"graph": "postgres", "other": "x"}, "managed": true}'


async def test_declare_does_not_refuse_a_running_process(owner, started) -> None:
    db = await started()
    n = await epoch(owner)
    await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", n)
    await write(db)
    assert await epoch(owner) == n


async def test_the_services_read_the_store_through_the_function_and_cannot_change_it(owner) -> None:
    svc = await asyncpg.connect(URL)

    async def as_service(sql: str) -> object:
        # The login holds nothing until it acts as its service role. SET LOCAL in a transaction of its own, as the runtime's units
        # do: a session-level SET ROLE does not survive a transaction pooler, which may run the next statement on another session.
        async with svc.transaction():
            await svc.execute(f"SET LOCAL ROLE pipeshub_{SERVICE}")
            return await svc.fetchval(sql)
    try:
        await owner.execute("UPDATE platform.deployment_profile SET profile = profile - 'stores'")
        assert await as_service("SELECT platform.profile_store('graph')") is None
        await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", await epoch(owner))
        assert await as_service("SELECT platform.profile_store('graph')") == "neo4j"
        with pytest.raises(asyncpg.InvalidParameterValueError):
            await as_service("SELECT platform.profile_store('kv')")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_service("SELECT profile FROM platform.deployment_profile")
        for fn in ("declare_profile_store", "switch_profile_store"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_service(f"SELECT platform.{fn}(1, 'graph', 'postgres')")
    finally:
        await svc.close()


async def test_a_process_on_another_graph_store_than_the_profile_names_does_not_start(owner, service_env, monkeypatch) -> None:
    await owner.execute("UPDATE platform.deployment_profile SET profile = profile - 'stores'")
    await check_profile_graph_store("neo4j")                       # nothing declared: any store starts
    await owner.fetchval("SELECT platform.declare_profile_store($1, 'graph', 'neo4j')", await epoch(owner))
    await check_profile_graph_store("neo4j")
    monkeypatch.setenv("DATA_STORE", "postgres")
    built = MagicMock()
    with patch("app.edition_services.PostgresGraphProvider", built), \
         pytest.raises(RuntimeError, match="names the graph store neo4j, but DATA_STORE is postgres"):
        await GraphDBProviderFactory.create_provider(MagicMock(), MagicMock())
    built.assert_not_called()


async def test_a_configured_but_unreachable_database_fails_the_start_closed(monkeypatch) -> None:
    monkeypatch.setenv("PG_CORE_URL", "postgresql://pipeshub_connectors_login@127.0.0.1:1/none")
    monkeypatch.setenv("PG_POOLER", "none")
    with pytest.raises(ConnectionLost):
        await check_profile_graph_store("neo4j")
