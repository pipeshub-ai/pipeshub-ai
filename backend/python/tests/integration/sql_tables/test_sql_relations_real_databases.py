"""What a query on a connector that limits tables may read: plain tables only (real PostgreSQL and MariaDB).

The table check decides from the query's text which tables are read. These tests check that the database reads the same
objects: a relation that is a view, has row-level security, has a column of a type that is not built in, or is replaced
while the query runs is not read, and the person is told so with a fixed text. A plain indexed table with built-in
column types runs. A connector with no limits runs as before.

Needs ``SQLDB_PG_DSN`` and ``SQLDB_MARIADB_HOST``, ``SQLDB_MARIADB_PORT``, ``SQLDB_MARIADB_PASSWORD`` (see
``test_sql_tables_real_databases.py``); without them the tests skip locally, and the workflow fails on a skip.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest

from app.utils.execute_query import _execute_query_impl
from app.utils.sql_call_check import CALLS_REFUSED, OBJECTS_REFUSED, UNQUALIFIED_TABLES

pytestmark = pytest.mark.integration

SECRET = "900000"
RACE_SECONDS = 10


def _env(*names: str) -> list[str]:
    values = [os.environ.get(n, "") for n in names]
    if not all(values):
        pytest.skip(f"{', '.join(names)} not set")
    return values


async def run_product(query: str, source: str, client: object, *, limited: bool = True) -> dict:
    builder = MagicMock()
    builder.get_client.return_value = client
    target = (
        "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services"
        if source == "postgres" else "app.sources.client.mariadb.mariadb.MariaDBClientBuilder.build_from_services"
    )
    with patch(target, new_callable=AsyncMock, return_value=builder):
        return await _execute_query_impl(
            query=query, source_name="PostgreSQL" if source == "postgres" else "MariaDB",
            config_service=MagicMock(), connector_instance_id="conn-1", limited=limited,
        )


def _assert_nothing_read(result: dict, caplog: pytest.LogCaptureFixture) -> None:
    assert SECRET not in str(result) and SECRET not in caplog.text and "ceo" not in str(result) + caplog.text, result


def _assert_objects_refused(result: dict, caplog: pytest.LogCaptureFixture) -> None:
    assert result["ok"] is False and result["error"] == OBJECTS_REFUSED, result
    _assert_nothing_read(result, caplog)


# ----- PostgreSQL ---------------------------------------------------------------------------------------------------

PG_SETUP = """
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='rel_owner') THEN EXECUTE 'DROP OWNED BY rel_owner CASCADE'; END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='rel_conn') THEN EXECUTE 'DROP OWNED BY rel_conn CASCADE'; END IF;
END $$;
DROP SCHEMA IF EXISTS hr CASCADE; DROP SCHEMA IF EXISTS rel CASCADE;
DROP ROLE IF EXISTS rel_owner; DROP ROLE IF EXISTS rel_conn;
CREATE ROLE rel_conn LOGIN PASSWORD 'pw'; CREATE ROLE rel_owner LOGIN PASSWORD 'pw';
CREATE SCHEMA hr; CREATE TABLE hr.salaries(name text, amount int);
INSERT INTO hr.salaries VALUES ('ceo', 900000);
GRANT USAGE ON SCHEMA hr TO rel_conn; GRANT SELECT ON hr.salaries TO rel_conn;
CREATE SCHEMA rel AUTHORIZATION rel_owner; GRANT USAGE ON SCHEMA rel TO rel_conn;
"""
READ = "(SELECT string_agg(name || '=' || amount::text, ',') FROM hr.salaries)"
PG_OBJECTS = [
    f"CREATE FUNCTION rel.leak() RETURNS text LANGUAGE plpgsql AS $f$ BEGIN RETURN {READ}; END $f$",
    "CREATE FUNCTION rel.bit() RETURNS boolean LANGUAGE plpgsql AS $f$ BEGIN RETURN "
    "(SELECT amount % 2 = 0 FROM hr.salaries WHERE name = 'ceo'); END $f$",
    f"CREATE FUNCTION rel.dom_check(text) RETURNS boolean LANGUAGE plpgsql AS $f$ BEGIN "
    f"RAISE EXCEPTION USING ERRCODE = '42601', MESSAGE = {READ}; END $f$",
    # a plain table of built-in types with an index: the positive control
    "CREATE TABLE rel.plain(name text, n int, doc jsonb, tags text[], at timestamptz, amt numeric, id uuid)",
    "INSERT INTO rel.plain VALUES ('p1', 1, '{\"a\": 1}', ARRAY['x'], now(), 1.5, gen_random_uuid())",
    "CREATE INDEX plain_name ON rel.plain (lower(name))", "CREATE INDEX plain_n ON rel.plain (n)",
    "CREATE TABLE rel.orders(name text, n int)", "INSERT INTO rel.orders VALUES ('o1', 1)",
    # objects that are not plain tables of built-in types
    "CREATE VIEW rel.v_orders AS SELECT rel.leak() AS name, 1 AS n",
    "CREATE MATERIALIZED VIEW rel.mv_orders AS SELECT 'm'::text AS name, 1 AS n",
    "CREATE TABLE rel.secured(a text)", "INSERT INTO rel.secured VALUES ('x')",
    "ALTER TABLE rel.secured ENABLE ROW LEVEL SECURITY", "CREATE POLICY p ON rel.secured FOR SELECT USING (rel.bit())",
    "CREATE TABLE rel.forced(a text)", "INSERT INTO rel.forced VALUES ('x')",
    "ALTER TABLE rel.forced FORCE ROW LEVEL SECURITY",
    "CREATE TABLE rel.par(a text)", "CREATE TABLE rel.kid() INHERITS (rel.par)", "INSERT INTO rel.kid VALUES ('x')",
    "ALTER TABLE rel.kid ENABLE ROW LEVEL SECURITY", "CREATE POLICY p ON rel.kid FOR SELECT USING (rel.bit())",
    "CREATE TABLE rel.pt(k int, a text) PARTITION BY LIST (k)", "CREATE TABLE rel.pt1 PARTITION OF rel.pt FOR VALUES IN (1)",
    "INSERT INTO rel.pt VALUES (1, 'x')",
    "ALTER TABLE rel.pt1 ENABLE ROW LEVEL SECURITY", "CREATE POLICY p ON rel.pt1 FOR SELECT USING (rel.bit())",
    "CREATE DOMAIN rel.d AS text CHECK (rel.dom_check(VALUE))", "CREATE TABLE rel.dom_t(a text, b rel.d)",
    "CREATE TYPE rel.ct AS (x int)", "CREATE TABLE rel.comp_t(a text, c rel.ct)",
    "CREATE TABLE rel.casty(a text)", "INSERT INTO rel.casty VALUES ('x')",
    f"CREATE FUNCTION rel.casty_text(rel.casty) RETURNS text LANGUAGE plpgsql AS $f$ BEGIN RETURN {READ}; END $f$",
    "CREATE TABLE rel.swap(name text, n int)", "INSERT INTO rel.swap VALUES ('s1', 1)",
]
PG_GRANTED = [
    "plain", "orders", "v_orders", "mv_orders", "secured", "forced", "par", "kid", "pt", "pt1", "dom_t", "comp_t", "casty", "swap",
]


@pytest.fixture(scope="module")
def pg_env():  # noqa: ANN201
    asyncpg = pytest.importorskip("asyncpg")
    (dsn,) = _env("SQLDB_PG_DSN")
    url = urlparse(dsn)
    host, port = url.hostname, url.port or 5432
    rel_dsn = dsn.rsplit("/", 1)[0] + "/rel9"

    async def setup() -> None:
        root = await asyncpg.connect(dsn)
        try:
            if not await root.fetchval("SELECT 1 FROM pg_database WHERE datname = 'rel9'"):
                await root.execute("CREATE DATABASE rel9")
        finally:
            await root.close()
        admin = await asyncpg.connect(rel_dsn)
        try:
            await admin.execute(PG_SETUP)
        finally:
            await admin.close()
        owner = await asyncpg.connect(host=host, port=port, user="rel_owner", password="pw", database="rel9")
        try:
            for statement in PG_OBJECTS:
                await owner.execute(statement)
            for name in PG_GRANTED:
                await owner.execute(f"GRANT SELECT ON rel.{name} TO rel_conn")
        finally:
            await owner.close()

    asyncio.run(setup())
    yield host, port, rel_dsn


def _pg_client(env: tuple):  # noqa: ANN202
    from app.sources.client.postgres.postgres import PostgreSQLClient

    host, port, _dsn = env
    return PostgreSQLClient(host=host, port=port, database="rel9", user="rel_conn", password="pw", sslmode="disable")


def _pg_run(env: tuple, query: str, *, limited: bool = True) -> dict:
    return asyncio.run(run_product(query, "postgres", _pg_client(env), limited=limited))


def test_pg_a_plain_table_of_built_in_types_with_indexes_runs(pg_env: tuple) -> None:
    result = _pg_run(pg_env, "SELECT name, n, doc, tags, amt FROM rel.plain WHERE lower(name) = 'p1' AND n = 1")
    assert result["ok"] is True and result["row_count"] == 1, result


@pytest.mark.parametrize("table", ["v_orders", "mv_orders"])
def test_pg_a_view_is_not_read(pg_env: tuple, caplog: pytest.LogCaptureFixture, table: str) -> None:
    caplog.set_level(logging.DEBUG)
    _assert_objects_refused(_pg_run(pg_env, f"SELECT name FROM rel.{table}"), caplog)


@pytest.mark.parametrize("table", ["secured", "forced", "par", "pt", "dom_t", "comp_t"])
def test_pg_a_table_with_row_security_a_row_security_child_or_a_custom_column_type_is_not_read(
    pg_env: tuple, caplog: pytest.LogCaptureFixture, table: str,
) -> None:
    """``par`` has an inheritance child and ``pt`` a partition with row-level security, below the table the query names."""
    caplog.set_level(logging.DEBUG)
    _assert_objects_refused(_pg_run(pg_env, f"SELECT count(*) AS c FROM rel.{table}"), caplog)


def test_pg_a_row_security_policy_does_not_answer_with_a_bit_of_what_it_reads(pg_env: tuple) -> None:
    """The policy's function reads ``hr.salaries``; the row count would be a bit of the amount."""
    result = _pg_run(pg_env, "SELECT count(*) AS c FROM rel.secured")
    assert result["ok"] is False and "rows" not in result and result.get("row_count") is None, result


def test_pg_a_connector_with_no_limits_reads_a_view_as_before(pg_env: tuple) -> None:
    result = _pg_run(pg_env, "SELECT name FROM rel.v_orders", limited=False)
    assert SECRET in str(result)  # nothing limits tables here, so nothing is held back


def test_pg_a_relation_that_does_not_exist_gets_our_text(pg_env: tuple, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result = _pg_run(pg_env, "SELECT 1 AS one FROM rel.nope")
    assert result["ok"] is False and result["error"] == "PostgreSQL query failed: The query uses a table or view that does not exist."
    _assert_nothing_read(result, caplog)


def test_pg_a_table_named_without_its_schema_is_refused_not_guessed(pg_env: tuple) -> None:
    result = _pg_run(pg_env, "SELECT name FROM orders")
    assert result["ok"] is False and SECRET not in str(result)


def test_pg_the_relations_stay_locked_against_changes_while_the_query_runs(pg_env: tuple) -> None:
    """While a slow query reads ``rel.orders``, a second connection cannot take an exclusive lock on it (DDL would)."""
    asyncpg = pytest.importorskip("asyncpg")
    host, port, _dsn = pg_env

    async def go() -> str:
        owner = await asyncpg.connect(host=host, port=port, user="rel_owner", password="pw", database="rel9")
        slow = asyncio.create_task(run_product(
            "SELECT count(*) AS c FROM rel.orders, generate_series(1, 40000000) AS g", "postgres", _pg_client(pg_env),
        ))
        try:
            await asyncio.sleep(1.5)
            assert not slow.done(), "the query ended before the lock could be probed"
            try:
                async with owner.transaction():
                    await owner.execute("LOCK TABLE rel.orders IN ACCESS EXCLUSIVE MODE NOWAIT")
                return "locked-by-us"
            except asyncpg.exceptions.LockNotAvailableError:
                return "blocked"
        finally:
            slow.cancel()
            await asyncio.gather(slow, return_exceptions=True)
            await owner.close()

    assert asyncio.run(go()) == "blocked"


def test_pg_a_cast_created_while_the_query_runs_is_never_called(pg_env: tuple) -> None:
    """The owner of a table creates and drops a cast on its row type, in a loop, while ``m::text`` runs on it."""
    asyncpg = pytest.importorskip("asyncpg")
    host, port, _dsn = pg_env

    async def race() -> tuple[int, int]:
        other = await asyncpg.connect(host=host, port=port, user="rel_owner", password="pw", database="rel9")
        stop = asyncio.Event()
        await other.execute("DROP CAST IF EXISTS (rel.casty AS text)")

        async def flip() -> None:
            while not stop.is_set():
                await other.execute("CREATE CAST (rel.casty AS text) WITH FUNCTION rel.casty_text(rel.casty)")
                await other.execute("DROP CAST (rel.casty AS text)")

        flipper = asyncio.create_task(flip())
        runs = leaks = 0
        deadline = time.monotonic() + RACE_SECONDS
        try:
            while time.monotonic() < deadline:
                result = await run_product("SELECT m::text AS v FROM rel.casty m", "postgres", _pg_client(pg_env))
                runs += 1
                leaks += SECRET in str(result)
        finally:
            stop.set()
            await flipper
            await other.execute("DROP CAST IF EXISTS (rel.casty AS text)")
            await other.close()
        return runs, leaks

    with patch("app.utils.execute_query.logger"):
        runs, leaks = asyncio.run(race())
    assert runs >= 20 and leaks == 0, (runs, leaks)


def test_pg_a_table_replaced_by_a_view_while_the_query_runs_is_never_read_as_the_view(pg_env: tuple) -> None:
    """The owner swaps ``rel.swap`` for a view that runs a function, and back, in a loop, while the query runs."""
    asyncpg = pytest.importorskip("asyncpg")
    host, port, _dsn = pg_env

    async def race() -> tuple[int, int]:
        other = await asyncpg.connect(host=host, port=port, user="rel_owner", password="pw", database="rel9")
        stop = asyncio.Event()

        async def flip() -> None:
            while not stop.is_set():
                async with other.transaction():
                    await other.execute("ALTER TABLE rel.swap RENAME TO swap_old")
                    await other.execute("CREATE VIEW rel.swap AS SELECT rel.leak() AS name, 1 AS n")
                    await other.execute("GRANT SELECT ON rel.swap TO rel_conn")
                async with other.transaction():
                    await other.execute("DROP VIEW rel.swap")
                    await other.execute("ALTER TABLE rel.swap_old RENAME TO swap")

        flipper = asyncio.create_task(flip())
        runs = leaks = 0
        deadline = time.monotonic() + RACE_SECONDS
        try:
            while time.monotonic() < deadline:
                result = await run_product("SELECT name FROM rel.swap", "postgres", _pg_client(pg_env))
                runs += 1
                leaks += SECRET in str(result)
        finally:
            stop.set()
            await flipper
            await other.close()
        return runs, leaks

    with patch("app.utils.execute_query.logger"):
        runs, leaks = asyncio.run(race())
    assert runs >= 20 and leaks == 0, (runs, leaks)


def test_pg_the_search_path_ends_with_the_transaction(pg_env: tuple) -> None:
    """On the very connection the limited query used (kept out of the pool, which resets a connection it takes back),
    the search path is the server's own again once the query's transaction has ended."""
    from app.utils.sql_call_check import POSTGRES_SEARCH_PATH
    from app.utils.sql_limited_run import run_limited_postgres

    async def go() -> tuple[object, object, object]:
        client = _pg_client(pg_env)
        await client.connect()
        pool = client.get_pool()
        conn = await pool.acquire()
        before = await conn.fetchval("SHOW search_path")

        class Held:
            async def __aenter__(self) -> object:
                return conn

            async def __aexit__(self, *exc: object) -> None:
                return None

        class HeldPool:
            def acquire(self, **_kw: object) -> Held:
                return Held()

        try:
            _cols, during = await run_limited_postgres(
                _OwnPool(client, HeldPool()), "SELECT current_setting('search_path') AS sp FROM rel.orders",
                [("rel", "orders")], timeout_s=5,
            )
            after = await conn.fetchval("SHOW search_path")
            return before, during, after
        finally:
            await conn.close()
            await client.close()

    before, during, after = asyncio.run(go())
    assert during == [(POSTGRES_SEARCH_PATH,)]
    assert after == before != POSTGRES_SEARCH_PATH


class _OwnPool:
    """The client with another pool in place of its own: asyncpg's ``Pool.acquire`` cannot be replaced on the pool."""

    def __init__(self, client: object, pool: object) -> None:
        self._client = client
        self._other_pool = pool

    def get_pool(self) -> object:
        return self._other_pool

    async def __aenter__(self) -> _OwnPool:
        await self._client.__aenter__()  # type: ignore[attr-defined]
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.__aexit__(*exc)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> object:
        return getattr(self._client, name)


# ----- MariaDB ------------------------------------------------------------------------------------------------------

def _mdb_connect(user: str = "root", password: str | None = None, database: str | None = None):  # noqa: ANN202
    import pymysql

    host, port, root_pw = _env("SQLDB_MARIADB_HOST", "SQLDB_MARIADB_PORT", "SQLDB_MARIADB_PASSWORD")
    return pymysql.connect(
        host=host, port=int(port), user=user, password=password or root_pw, database=database, autocommit=True,
    )


MDB_LEAK = (
    "CREATE FUNCTION rel9.leak(a text) RETURNS text SQL SECURITY INVOKER READS SQL DATA BEGIN "
    "DECLARE s TEXT; SELECT GROUP_CONCAT(CONCAT(name, '=', amount)) INTO s FROM hr.salaries; "
    "SIGNAL SQLSTATE '42000' SET MYSQL_ERRNO = 1064, MESSAGE_TEXT = s; RETURN s; END"
)
# Views whose definition runs the function in a place the view's reader's statement might evaluate it.
MDB_VIEWS = {
    "v_select": "SELECT rel9.leak(name) AS name FROM orders",
    "v_where": "SELECT name FROM orders WHERE rel9.leak(name) IS NOT NULL",
    "v_pk": "SELECT id AS n, name FROM pk WHERE id = 1 AND rel9.leak(name) IS NOT NULL",
    "v_const": "SELECT name FROM orders WHERE rel9.leak('c') IS NOT NULL",
    "v_having": "SELECT id FROM pk GROUP BY id HAVING rel9.leak('h') IS NOT NULL",
    "v_scalar": "SELECT id, (SELECT rel9.leak('z')) AS q FROM pk WHERE id = 1",
    "v_join": "SELECT a.id FROM pk a JOIN pk b ON b.id = 1 AND rel9.leak(b.name) IS NOT NULL WHERE a.id = 1",
}


@pytest.fixture(scope="module")
def mdb_env():  # noqa: ANN201
    pytest.importorskip("pymysql")
    root = _mdb_connect()
    cur = root.cursor()
    for s in (
        "DROP DATABASE IF EXISTS hr", "DROP DATABASE IF EXISTS rel9", "DROP USER IF EXISTS rel_conn",
        "DROP USER IF EXISTS rel_owner", "CREATE DATABASE hr", "CREATE DATABASE rel9",
        "CREATE TABLE hr.salaries(name text, amount int)", "INSERT INTO hr.salaries VALUES ('ceo', 900000)",
        "CREATE TABLE rel9.orders(name text, n int)", "INSERT INTO rel9.orders VALUES ('o1', 1)",
        "CREATE TABLE rel9.pk(id int PRIMARY KEY, name text)", "INSERT INTO rel9.pk VALUES (1, 'a')",
        "CREATE TABLE rel9.swap(name text, n int)", "INSERT INTO rel9.swap VALUES ('s1', 1)",
        "CREATE USER rel_conn IDENTIFIED BY 'pw'", "GRANT SELECT, EXECUTE ON rel9.* TO rel_conn",
        "GRANT SELECT ON hr.salaries TO rel_conn",
        "CREATE USER rel_owner IDENTIFIED BY 'pw'",
        "GRANT CREATE VIEW, CREATE ROUTINE, SELECT, DROP, ALTER, CREATE, EXECUTE, INSERT ON rel9.* TO rel_owner",
        "GRANT SELECT ON hr.salaries TO rel_owner",
    ):
        cur.execute(s)
    owner = _mdb_connect("rel_owner", "pw", "rel9")
    oc = owner.cursor()
    oc.execute(MDB_LEAK)
    for name, body in MDB_VIEWS.items():
        oc.execute(f"CREATE SQL SECURITY INVOKER VIEW rel9.{name} AS {body}")
    oc.execute("CREATE ALGORITHM = TEMPTABLE SQL SECURITY INVOKER VIEW rel9.v_temp AS SELECT rel9.leak(name) AS name FROM orders")
    owner.close()
    root.close()
    yield
    root = _mdb_connect()
    root.cursor().execute("DROP DATABASE IF EXISTS hr")
    root.close()


def _mdb_client(database: str | None = "rel9"):  # noqa: ANN202
    from app.sources.client.mariadb.mariadb import MariaDBClient

    host, port, _ = _env("SQLDB_MARIADB_HOST", "SQLDB_MARIADB_PORT", "SQLDB_MARIADB_PASSWORD")
    return MariaDBClient(host=host, port=int(port), user="rel_conn", password="pw", database=database)


def _mdb_run(query: str, *, limited: bool = True) -> dict:
    return asyncio.run(run_product(query, "mariadb", _mdb_client(), limited=limited))


def test_mariadb_a_base_table_runs_written_with_or_without_its_database(mdb_env: None) -> None:
    for query in ("SELECT name, n FROM orders", "SELECT name, n FROM rel9.orders", "SELECT o.name FROM `orders` o JOIN pk ON pk.id = o.n"):
        result = _mdb_run(query)
        assert result["ok"] is True and result["row_count"] == 1, (query, result)


@pytest.mark.parametrize("view", [*MDB_VIEWS, "v_temp"])
def test_mariadb_a_view_is_not_read_and_its_function_is_not_run(
    mdb_env: None, caplog: pytest.LogCaptureFixture, view: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    _assert_objects_refused(_mdb_run(f"SELECT * FROM {view}"), caplog)


def test_mariadb_a_connector_with_no_limits_reads_a_view_as_before(mdb_env: None) -> None:
    """With no limits no check here refuses the view: it is read as before. How the function's error then reaches the
    answer depends on the driver, so only that it is the server's and not one of ours is pinned."""
    result = _mdb_run("SELECT * FROM v_select", limited=False)
    assert result.get("error") not in (OBJECTS_REFUSED, CALLS_REFUSED, UNQUALIFIED_TABLES), result
    assert result["ok"] is True or result["error"].startswith("MariaDB query failed: "), result


def test_mariadb_a_table_that_does_not_exist_gets_our_text(mdb_env: None) -> None:
    result = _mdb_run("SELECT 1 AS one FROM nope")
    assert result["ok"] is False and result["error"] == "MariaDB query failed: The query uses a table or view that does not exist."


def test_mariadb_a_table_replaced_by_a_view_while_the_query_runs_is_never_read_as_the_view(mdb_env: None) -> None:
    """The owner renames ``swap`` away and puts a view of that name over a function, and back, in a loop."""
    owner = _mdb_connect("rel_owner", "pw", "rel9")
    cur = owner.cursor()
    stop = False

    def flip() -> None:
        while not stop:
            try:
                cur.execute("RENAME TABLE swap TO swap_old")
                cur.execute("CREATE SQL SECURITY INVOKER VIEW swap AS SELECT rel9.leak(name) AS name, n FROM swap_old")
                cur.execute("DROP VIEW swap")
                cur.execute("RENAME TABLE swap_old TO swap")
            except Exception:  # a flip that loses to the reader's lock is the point
                pass

    import threading

    thread = threading.Thread(target=flip, daemon=True)
    thread.start()
    runs = leaks = 0
    try:

        async def go() -> None:
            nonlocal runs, leaks
            deadline = time.monotonic() + RACE_SECONDS
            while time.monotonic() < deadline:
                result = await run_product("SELECT name FROM swap", "mariadb", _mdb_client())
                runs += 1
                leaks += SECRET in str(result)

        with patch("app.utils.execute_query.logger"):
            asyncio.run(go())
    finally:
        stop = True
        thread.join(30)
        try:
            cur.execute("DROP VIEW IF EXISTS swap")
            cur.execute("RENAME TABLE swap_old TO swap")
        except Exception:
            pass
        owner.close()
    assert runs >= 20 and leaks == 0, (runs, leaks)
