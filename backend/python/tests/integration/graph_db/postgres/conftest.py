"""PostgreSQL graph provider fixtures. Need a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.core.db import DbConfig, KernelDB
from app.core.org_context import OrgContext, bind
from app.plugins.telemetry.modules import kg_metrics
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.provider import PostgresGraphProvider

from .pg_support import KG_TABLES

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator
    from contextlib import AbstractContextManager

    from .test_access import World

@pytest.fixture(autouse=True)
def _provider_contract_tests_skip_schema_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise the provider's mechanics (deletes, hierarchy, trash, access, projection) on hand-built
    nodes and edges, not payloads the application writes, so graph schema validation is off for this folder.
    ``test_schema_enforcement.py`` turns it back on and checks it on a real database."""
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")


@pytest.fixture(autouse=True)
def _fresh_literal_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The literals kg vouched for, the connectors' class indexes and root facts are kept per process (``kg.read.LITERALS_KEPT``, ``CLASSES_KEPT``,
    ``ROOT_FACTS_KEPT``): each test starts with none, and
    what it kept (from a patched statement too) goes with it, as do the size gauges' values."""
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    monkeypatch.setattr(kg_read, "ROOT_FACTS_KEPT", kg_read._root_facts_kept())
    monkeypatch.setattr(kg_read, "ROOT_SEEN", {})
    kg_metrics.READ_LITERAL_CACHE_SIZE.set(value=0)          # the gauges follow the caches: none kept
    kg_metrics.READ_CLASS_CACHE_SIZE.set(value=0)
    kg_metrics.READ_ROOT_FACTS_SIZE.set(value=0)
    yield
    kg_metrics.READ_LITERAL_CACHE_SIZE.set(value=0)
    kg_metrics.READ_CLASS_CACHE_SIZE.set(value=0)
    kg_metrics.READ_ROOT_FACTS_SIZE.set(value=0)


@pytest.fixture(autouse=True)
def _no_background_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader repeats 1 % of its answers by the walk on a task of its own, which calls ``decide`` again: a test that counts the decisions of its call would sometimes see two. Tests of the sample set it themselves."""
    monkeypatch.setenv("PG_KG_SHADOW_SAMPLE", "0")


TABLE_LOCK_KEY = 0x6B675F7461626C65       # the advisory lock that runs a ``pg_table_lock`` test alone
TABLE_LOCK_GATE = TABLE_LOCK_KEY + 1        # held by the marked test that waits for the lock: no other test takes it shared meanwhile
_POLL_S = 0.1
_FOLDER = Path(__file__).parent
LOCK_HOLDER = pytest.StashKey[int]()       # the backend that holds the lock for the test


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    """xdist workers share one database. A test marked ``pg_table_lock`` (a table lock, an index dropped or built, statistics written or analysed) holds this lock exclusively and every other test
    of the folder holds it shared, so the marked one runs while no other test of the folder does: a read queued behind its table lock waits out its
    ``lock_timeout`` and the walk answers, which fails a sibling that counts kg's answers. The lock is taken outside pytest-timeout's timer (this wrapper is the
    outer one): the wait for the tests running in other workers is not part of a test's own time."""
    if not os.environ.get("PG_CORE_URL") or _FOLDER not in item.path.parents:      # a session hook: it sees every test of the run
        yield
        return
    loop = asyncio.new_event_loop()          # no loop runs here, and the test's own loop is not made yet
    try:
        con = loop.run_until_complete(asyncpg.connect(os.environ["PG_CORE_URL"]))
        try:
            alone = item.get_closest_marker("pg_table_lock") is not None
            item.stash[LOCK_HOLDER] = con.get_server_pid()
            loop.run_until_complete(_take(con, alone=alone))
            yield
        finally:
            loop.run_until_complete(con.close())        # the session's advisory locks end with it
    finally:
        loop.close()


async def _take(con: asyncpg.Connection, *, alone: bool) -> None:
    """The folder lock, waited for by short tries: a session blocked in a statement holds a snapshot, and that snapshot would keep a marked test's VACUUM from
    removing the rows its own test deleted or updated (dead index entries its plan gates then count). A marked test first holds the gate, so that the tests
    arriving meanwhile wait and it is not starved; the others take the gate shared only for a moment."""
    if alone:
        while not await con.fetchval("SELECT pg_try_advisory_lock($1)", TABLE_LOCK_GATE):  # noqa: ASYNC110 -- polled on purpose: a blocking wait holds a snapshot
            await asyncio.sleep(_POLL_S)
        while not await con.fetchval("SELECT pg_try_advisory_lock($1)", TABLE_LOCK_KEY):  # noqa: ASYNC110
            await asyncio.sleep(_POLL_S)
        return
    while True:
        if await con.fetchval("SELECT pg_try_advisory_lock_shared($1)", TABLE_LOCK_GATE):
            got = await con.fetchval("SELECT pg_try_advisory_lock_shared($1)", TABLE_LOCK_KEY)
            await con.execute("SELECT pg_advisory_unlock_shared($1)", TABLE_LOCK_GATE)
            if got:
                return
        await asyncio.sleep(_POLL_S)


@pytest.fixture
def pg_required() -> None:
    """Skips a test that builds its own ``KernelDB`` where no database is configured; ``pg_db`` has it too."""
    if not os.environ.get("PG_CORE_URL"):
        pytest.skip("PG_CORE_URL is not set")


@pytest.fixture
async def pg_db(pg_required: None) -> AsyncIterator[KernelDB]:
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    yield db
    await db.close()


@pytest.fixture
def pg_provider(pg_db) -> PostgresGraphProvider:
    return PostgresGraphProvider(logging.getLogger("pg-graph"), pg_db)


@pytest.fixture
def pg_service_provider(pg_db) -> PostgresGraphProvider:
    """The provider class the services build (``app.edition_services``), for a test of a service end to end; ``pg_provider`` is the
    provider these tests' mechanics are written for."""
    from app.edition_services import PostgresGraphProvider as ServiceProvider

    return ServiceProvider(logging.getLogger("pg-graph"), pg_db)


@pytest.fixture
def org_ctx() -> Callable[[str], AbstractContextManager]:
    """``with org_ctx("org-1"):`` binds the ambient org for the block."""
    def make(org: str) -> AbstractContextManager:
        return bind(OrgContext(org, None, "job", "job:test", "t"))
    return make


@pytest.fixture
async def orgs(pg_provider, pg_db, org_ctx) -> AsyncIterator[Callable[[], World]]:
    """``orgs()`` makes a fresh org's world; every one is removed afterwards."""
    from .test_access import World, _org

    made: list[str] = []

    def make() -> World:
        made.append(_org())
        return World(pg_provider, made[-1])
    yield make
    for org in made:
        with org_ctx(org):
            await pg_db.run(lambda tx, o=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
            await pg_db.run(lambda tx, o=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


@pytest.fixture
async def kg_statistics_held() -> AsyncIterator[None]:
    """The statistics of the kg tables change only when the test says so. The tables autoanalyze after 200 rows and 2 % of their
    size, so the rows this test adds could be analyzed by the server at any moment between the insert and the plan check: the
    ``after_first_load`` case then planned from statistics it had not been told about, and ``after_analyze`` from a second pass."""
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        for table in KG_TABLES:
            await con.execute(f"ALTER TABLE {table} SET (autovacuum_enabled = false)")
        yield
    finally:
        for table in KG_TABLES:
            await con.execute(f"ALTER TABLE {table} RESET (autovacuum_enabled)")
        await con.close()
