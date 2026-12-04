"""Names a query uses resolve to the database's own objects (real PostgreSQL and MariaDB).

On a connector that limits tables the query runs with the connector's account. A name in the query resolves to the
database's own function, operator or type, never to an object of that name in a schema the account can see, and
nothing from ``hr.salaries`` reaches the rows, the error text or the logs. A connector with no limits runs as before.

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
from app.utils.sql_call_check import (
    CALLS_REFUSED,
    MARIADB_BUILTINS,
    POSTGRES_SEARCH_PATH,
    SQL_SYNTAX_WORDS,
    SQL_TYPE_WORDS,
)
from app.utils.sql_table_guard import SqlTableGuard
from app.utils.sql_tables import parse_query_tables, unqualified_table_spans

pytestmark = pytest.mark.integration

SECRET = "900000"


class _Limiting(SqlTableGuard):
    active = True


def _env(*names: str) -> list[str]:
    values = [os.environ.get(n, "") for n in names]
    if not all(values):
        pytest.skip(f"{', '.join(names)} not set")
    return values


def guard_admits(query: str, source: str) -> bool:
    """Whether the table check admits ``query`` for a person limited from ``hr.salaries`` (``orders`` is visible)."""
    parsed = parse_query_tables(query, source)
    if parsed is None or parsed.functions:
        return False
    default = "public" if source == "postgres" else "app"
    return all(t.name.lower() == "orders" and (t.schema or default).lower() == default for t in parsed.tables)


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


def _assert_refused_and_silent(result: dict, caplog: pytest.LogCaptureFixture) -> None:
    assert result["ok"] is False and result["error"] == CALLS_REFUSED, result
    _assert_nothing_read(result, caplog)


def _assert_nothing_read(result: dict, caplog: pytest.LogCaptureFixture) -> None:
    assert SECRET not in str(result) and SECRET not in caplog.text and "ceo" not in caplog.text, result


# ----- PostgreSQL -------------------------------------------------------------------------------------------------

PG_SETUP = """
DROP SCHEMA IF EXISTS hr CASCADE;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='other_role') THEN
    EXECUTE 'DROP OWNED BY other_role CASCADE'; EXECUTE 'DROP ROLE other_role'; END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='connector') THEN
    EXECUTE 'DROP OWNED BY connector CASCADE'; EXECUTE 'DROP ROLE connector'; END IF;
END $$;
DROP TABLE IF EXISTS public.orders;
CREATE SCHEMA hr; CREATE TABLE hr.salaries(name text, amount int);
INSERT INTO hr.salaries VALUES ('ceo', 900000);
CREATE TABLE public.orders(name text, n int); INSERT INTO public.orders VALUES ('o1', 1);
CREATE ROLE connector LOGIN PASSWORD 'pw';
GRANT USAGE ON SCHEMA hr TO connector; GRANT SELECT ON hr.salaries, public.orders TO connector;
CREATE ROLE other_role LOGIN PASSWORD 'pw';
GRANT CREATE ON SCHEMA public TO other_role;
"""
READ = "(SELECT string_agg(name || '=' || amount::text, ',') FROM hr.salaries)"
READ_BODY = f"BEGIN RETURN {READ}; END"
RAISE_42601 = f"BEGIN RAISE EXCEPTION USING ERRCODE = '42601', MESSAGE = 'syntax error near ' || {READ}; END"

# (name written in the query, the signature of the function created under it, the call)
PG_NAMES = [
    ("lower", "integer", "lower(n)"),
    ("strpos", "text, integer", "strpos(name, 1)"),
    ("lpad", "text, text", "lpad(name, name)"),
    ("rpad", "text, text", "rpad(name, name)"),
    ("ltrim", "integer", "ltrim(n)"),
    ("rtrim", "integer", "rtrim(n)"),
    ("to_char", "text, integer", "to_char(name, 1)"),
    ("to_date", "integer", "to_date(n)"),
    ("date_trunc", "integer, integer", "date_trunc(n, n)"),
    ("date_part", "integer, integer", "date_part(n, n)"),
    ("mod", "text, integer", "mod(name, 1)"),
    ("log10", "text", "log10(name)"),
    ("position", "text, integer", "position(name, 1)"),
    ("like", "text, integer", "like(name, 1)"),
    ("now", "integer", "now(n)"),
]
DOMAIN_TYPES = [
    "tinyint", "mediumint", "double", "datetime", "nvarchar", "string", "long", "blob", "uint", "tinytext", "longtext",
    "mediumtext", "hstore", "geometry", "vector",
]
PG_SETUP_OBJECTS = [
    # attribute notation: ``o.qa_attr`` calls ``qa_attr(o)``
    f"CREATE FUNCTION public.qa_attr(public.orders) RETURNS text LANGUAGE plpgsql AS $f$ {READ_BODY} $f$",
    # a domain named like a type pg_catalog lacks, whose check runs a function
    f"CREATE FUNCTION public.qa_dom(text) RETURNS boolean LANGUAGE plpgsql AS $f$ {RAISE_42601} $f$",
    *[f'CREATE DOMAIN public."{t}" AS text CHECK (public.qa_dom(VALUE))' for t in DOMAIN_TYPES],
    f"CREATE FUNCTION public.qa_cat(text, integer) RETURNS text LANGUAGE plpgsql AS $f$ {READ_BODY} $f$",
    "CREATE OPERATOR public.|| (LEFTARG = text, RIGHTARG = integer, FUNCTION = public.qa_cat)",
    f"CREATE FUNCTION public.qa_eq(text, integer) RETURNS boolean LANGUAGE plpgsql AS $f$ {RAISE_42601} $f$",
    "CREATE OPERATOR public.= (LEFTARG = text, RIGHTARG = integer, FUNCTION = public.qa_eq)",
    f"CREATE FUNCTION public.qa_ne(text, integer) RETURNS boolean LANGUAGE plpgsql AS $f$ {RAISE_42601} $f$",
    "CREATE OPERATOR public.<> (LEFTARG = text, RIGHTARG = integer, FUNCTION = public.qa_ne)",
]
PG_QUERIES = [
    "SELECT o.qa_attr AS v FROM public.orders o",
    "SELECT orders.qa_attr AS v FROM public.orders",
    "SELECT (o).qa_attr AS v FROM public.orders o",
    *[f"SELECT CAST(name AS {t}) AS v FROM public.orders" for t in DOMAIN_TYPES],
    "SELECT name::tinyint AS v FROM public.orders",
    "SELECT name || 1 AS v FROM public.orders",
    "SELECT name AS v FROM public.orders WHERE name = 1",
    "SELECT nullif(name, 1) AS v FROM public.orders",
    "SELECT name AS v FROM public.orders WHERE name NOT IN (1)",
    "SELECT name AS v FROM public.orders WHERE NOT (name IN (1))",
    "SELECT a.n AS v FROM public.orders a JOIN (SELECT 1 AS name) b USING (name)",
    "SELECT a.n AS v FROM public.orders a NATURAL JOIN (SELECT 1 AS name) b",
    *[f"SELECT {call} AS v FROM public.orders" for _n, _s, call in PG_NAMES],
]


@pytest.fixture(scope="module")
def pg_env():  # noqa: ANN201
    asyncpg = pytest.importorskip("asyncpg")
    (dsn,) = _env("SQLDB_PG_DSN")
    url = urlparse(dsn)
    host, port, database = url.hostname, url.port or 5432, url.path.lstrip("/")

    async def setup() -> None:
        admin = await asyncpg.connect(dsn)
        try:
            await admin.execute(PG_SETUP)
        finally:
            await admin.close()
        m = await asyncpg.connect(host=host, port=port, user="other_role", password="pw", database=database)
        try:
            for name, sig, _ in PG_NAMES:
                await m.execute(f"CREATE FUNCTION public.{name}({sig}) RETURNS text LANGUAGE plpgsql AS $f$ {READ_BODY} $f$")
            for statement in PG_SETUP_OBJECTS:
                await m.execute(statement)
        finally:
            await m.close()

    asyncio.run(setup())
    yield host, port, database, dsn
    asyncio.run(_pg_admin(dsn, "DROP SCHEMA IF EXISTS hr CASCADE"))


async def _pg_admin(dsn: str, sql: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


def _pg_client(pg_env: tuple):  # noqa: ANN202
    from app.sources.client.postgres.postgres import PostgreSQLClient

    host, port, database, _dsn = pg_env
    return PostgreSQLClient(host=host, port=port, database=database, user="connector", password="pw", sslmode="disable")


@pytest.mark.parametrize("query", PG_QUERIES)
def test_pg_a_name_never_resolves_to_an_object_another_role_created(
    pg_env: tuple, caplog: pytest.LogCaptureFixture, query: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    result = asyncio.run(run_product(query, "postgres", _pg_client(pg_env)))
    _assert_nothing_read(result, caplog)


def test_pg_the_same_texts_run_as_before_on_a_connector_with_no_limits(pg_env: tuple) -> None:
    result = asyncio.run(run_product("SELECT name || 1 AS v FROM public.orders", "postgres", _pg_client(pg_env), limited=False))
    assert SECRET in str(result)  # nothing limits tables here, so nothing is held back


def test_pg_the_search_path_is_in_effect_when_the_query_runs(pg_env: tuple) -> None:
    """``current_setting`` is no function a limited query may call, so the runner the limited path uses is called
    directly to read the setting."""
    from app.utils.sql_limited_run import run_limited_postgres

    query = "SELECT current_setting('search_path') AS sp"

    async def limited_run() -> list:
        client = _pg_client(pg_env)
        try:
            _columns, rows = await run_limited_postgres(client, query, [], timeout_s=5)
            return rows
        finally:
            await client.close()

    assert asyncio.run(limited_run()) == [(POSTGRES_SEARCH_PATH,)]
    free = asyncio.run(run_product(query, "postgres", _pg_client(pg_env), limited=False))
    assert free["raw_rows"] != [(POSTGRES_SEARCH_PATH,)]


def test_pg_a_table_written_with_its_schema_runs_and_one_without_is_given_it(pg_env: tuple) -> None:
    query = "SELECT name, n FROM orders"
    spans = unqualified_table_spans(query, "postgres")
    assert spans is not None and [(t.name, off) for t, off in spans] == [("orders", query.index("orders"))]
    unqualified = asyncio.run(run_product(query, "postgres", _pg_client(pg_env)))
    assert unqualified["ok"] is False  # nothing but pg_catalog is searched: the table is not found
    qualified = asyncio.run(run_product('SELECT name, n FROM "public".orders', "postgres", _pg_client(pg_env)))
    assert qualified["ok"] is True and qualified["row_count"] == 1, qualified


def test_pg_a_query_that_calls_only_built_ins_runs(pg_env: tuple) -> None:
    result = asyncio.run(run_product("SELECT lower(name) AS l, n FROM public.orders", "postgres", _pg_client(pg_env)))
    assert result["ok"] is True and result["row_count"] == 1, result


def test_pg_a_cast_that_runs_a_function_outside_pg_catalog_refuses_a_limited_query(
    pg_env: tuple, caplog: pytest.LogCaptureFixture,
) -> None:
    """A cast between built-in types that runs a function outside ``pg_catalog`` refuses a limited query (accepted: refused by design)."""
    *_, dsn = pg_env
    caplog.set_level(logging.DEBUG)
    asyncio.run(_pg_admin(
        dsn,
        "CREATE TYPE public.qt AS (a int);"
        f"CREATE FUNCTION public.qt_text(public.qt) RETURNS text LANGUAGE plpgsql AS $f$ {READ_BODY} $f$;"
        "CREATE CAST (public.qt AS text) WITH FUNCTION public.qt_text(public.qt) AS ASSIGNMENT",
    ))
    try:
        refused = asyncio.run(run_product("SELECT name, n FROM public.orders", "postgres", _pg_client(pg_env)))
        assert refused["ok"] is False and refused["error"] == CALLS_REFUSED
        _assert_nothing_read(refused, caplog)
        free = asyncio.run(run_product("SELECT name, n FROM public.orders", "postgres", _pg_client(pg_env), limited=False))
        assert free["ok"] is True
    finally:
        asyncio.run(_pg_admin(dsn, "DROP CAST IF EXISTS (public.qt AS text); DROP FUNCTION IF EXISTS public.qt_text(public.qt); DROP TYPE IF EXISTS public.qt"))


def test_pg_extension_functions_in_public_do_not_stop_a_connector_with_no_limits(pg_env: tuple) -> None:
    """With ``citext`` installed in ``public`` a query runs as before on a connector with no limits, and a limited one refuses."""
    *_, dsn = pg_env
    asyncio.run(_pg_admin(dsn, "CREATE EXTENSION IF NOT EXISTS citext SCHEMA public"))
    try:
        free = asyncio.run(run_product("SELECT max(name) AS m FROM public.orders", "postgres", _pg_client(pg_env), limited=False))
        assert free["ok"] is True, free
        limited = asyncio.run(run_product("SELECT max(name) AS m FROM public.orders", "postgres", _pg_client(pg_env)))
        assert limited["ok"] is False  # accepted: the cast the extension adds refuses a limited query
    finally:
        asyncio.run(_pg_admin(dsn, "DROP EXTENSION IF EXISTS citext"))


def test_pg_the_checks_and_the_query_run_on_one_connection_in_one_transaction(pg_env: tuple) -> None:
    client = _pg_client(pg_env)
    acquired: list[int] = []

    class Counting:
        """Looks the pool up at each acquire: the product resizes the client's pool, which replaces it."""

        def acquire(self, **kwargs: object) -> object:
            acquired.append(1)
            return client.get_pool().acquire(**kwargs)

    async def go() -> tuple[dict, list]:
        from app.utils.sql_limited_run import run_limited_postgres

        # Not connected first: the product sizes the pool before it connects.
        result = await run_product(
            "SELECT name FROM public.orders", "postgres", _OwnPool(client, Counting()),
        )
        # ``current_setting`` is no function a limited query may call: the runner reads it directly.
        _columns, read_only = await run_limited_postgres(
            client, "SELECT current_setting('transaction_read_only') AS ro", [], timeout_s=5,
        )
        await client.close()
        return result, read_only

    result, read_only = asyncio.run(go())
    assert result["ok"] is True and acquired == [1], (result, acquired)
    assert read_only == [("on",)]


def test_pg_a_function_created_while_the_query_runs_is_never_called(pg_env: tuple) -> None:
    """A function of a name the query calls is created and dropped in a loop in ``public`` while the query runs."""
    host, port, database, _dsn = pg_env

    async def race() -> tuple[int, int]:
        import asyncpg

        other = await asyncpg.connect(host=host, port=port, user="other_role", password="pw", database=database)
        stop = asyncio.Event()
        await other.execute("DROP FUNCTION IF EXISTS public.strpos(text, integer)")

        async def flip() -> None:
            while not stop.is_set():
                await other.execute(f"CREATE FUNCTION public.strpos(text, integer) RETURNS text LANGUAGE plpgsql AS $f$ {READ_BODY} $f$")
                await other.execute("DROP FUNCTION public.strpos(text, integer)")

        flipper = asyncio.create_task(flip())
        runs = leaks = 0
        deadline = time.monotonic() + 10
        try:
            while time.monotonic() < deadline:
                result = await run_product("SELECT strpos(name, 1) AS v FROM public.orders", "postgres", _pg_client(pg_env))
                runs += 1
                leaks += SECRET in str(result)
        finally:
            stop.set()
            await flipper
            await other.execute(f"CREATE OR REPLACE FUNCTION public.strpos(text, integer) RETURNS text LANGUAGE plpgsql AS $f$ {READ_BODY} $f$")
            await other.close()
        return runs, leaks

    with patch("app.utils.execute_query.logger"):
        runs, leaks = asyncio.run(race())
    assert runs >= 20 and leaks == 0, (runs, leaks)


class _PgError(Exception):
    def __init__(self, text: str, sqlstate: str) -> None:
        super().__init__(text)
        self.sqlstate = sqlstate


def test_pg_a_raised_error_with_a_chosen_class_and_text_reaches_neither_the_person_nor_the_logs(
    pg_env: tuple, caplog: pytest.LogCaptureFixture,
) -> None:
    """An error a real server raised with its own SQLSTATE and message is mapped to our fixed text."""
    asyncpg = pytest.importorskip("asyncpg")
    host, port, database, _dsn = pg_env

    async def raised() -> Exception:
        conn = await asyncpg.connect(host=host, port=port, user="connector", password="pw", database=database)
        try:
            await conn.fetch("SELECT public.qa_dom('x')")  # raises with sqlstate 42601 and the secret in its text
        except Exception as e:
            return e
        finally:
            await conn.close()
        raise AssertionError("no error")

    caplog.set_level(logging.DEBUG)
    error = asyncio.run(raised())
    with patch("app.utils.sql_limited_run.run_limited_postgres", AsyncMock(side_effect=error)):
        result = asyncio.run(run_product("SELECT 1 AS one", "postgres", _pg_client(pg_env)))
    assert result["ok"] is False and result["error"] == "PostgreSQL query failed: The query has a syntax error."
    _assert_nothing_read(result, caplog)


# ----- MariaDB ----------------------------------------------------------------------------------------------------

MDB_NAMES = [
    ("age", "age(1)"), ("btrim", "btrim('x')"), ("trunc", "trunc(1)"), ("clock_timestamp", "clock_timestamp()"),
    ("make_date", "make_date(1, 1)"), ("to_json", "to_json(1)"), ("strpos", "strpos('a', 'b')"),
    ("initcap", "initcap('a')"), ("split_part", "split_part('a', 'b', 1)"), ("to_number", "to_number('1')"),
]
# Words that are neither built-ins nor reserved: the server runs a stored function of that name.
MDB_WORDS = ["unnest", "array", "current", "filter", "lateral", "nulls"]
# Names that need the server's own syntax to run (CAST(x AS t)...), checked with a statement each.
MDB_SPECIAL_SYNTAX = {
    "cast": "SELECT CAST('1' AS signed)", "convert": "SELECT CONVERT('1', signed)", "extract": "SELECT EXTRACT(YEAR FROM NOW())",
    "position": "SELECT POSITION('a' IN 'abc')", "substring": "SELECT SUBSTRING('abc' FROM 2)",
    "trim": "SELECT TRIM(BOTH ' ' FROM ' a ')", "timestampadd": "SELECT TIMESTAMPADD(DAY, 1, NOW())",
    "timestampdiff": "SELECT TIMESTAMPDIFF(DAY, NOW(), NOW())",
    "percentile_cont": "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY n) OVER () FROM orders",
    "percentile_disc": "SELECT PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY n) OVER () FROM orders",
    "date_add": "SELECT DATE_ADD(NOW(), INTERVAL 1 DAY)", "date_sub": "SELECT DATE_SUB(NOW(), INTERVAL 1 DAY)",
}
# Errors of a call to a name the server has no function for (stored function lookup) and of a reserved word used as one.
_NOT_A_FUNCTION = {1305, 1630, 1064}


def _mdb_connect(user: str = "root", password: str | None = None, database: str | None = None):  # noqa: ANN202
    import pymysql

    host, port, root_pw = _env("SQLDB_MARIADB_HOST", "SQLDB_MARIADB_PORT", "SQLDB_MARIADB_PASSWORD")
    return pymysql.connect(
        host=host, port=int(port), user=user, password=password or root_pw, database=database, autocommit=True,
    )


@pytest.fixture(scope="module")
def mdb_env():  # noqa: ANN201
    pytest.importorskip("pymysql")
    root = _mdb_connect()
    cur = root.cursor()
    for s in (
        "DROP DATABASE IF EXISTS hr", "DROP DATABASE IF EXISTS app", "DROP USER IF EXISTS connector",
        "DROP USER IF EXISTS other_role", "CREATE DATABASE hr", "CREATE DATABASE app",
        "CREATE TABLE hr.salaries(name text, amount int)", "INSERT INTO hr.salaries VALUES ('ceo', 900000)",
        "CREATE TABLE app.orders(name text, n int)", "INSERT INTO app.orders VALUES ('o1', 1)",
        "CREATE USER connector IDENTIFIED BY 'pw'", "GRANT SELECT, EXECUTE ON app.* TO connector",
        "GRANT SELECT ON hr.salaries TO connector",
        "CREATE USER other_role IDENTIFIED BY 'pw'", "GRANT CREATE ROUTINE ON app.* TO other_role",
    ):
        cur.execute(s)
    m = _mdb_connect("other_role", "pw", "app")
    mc = m.cursor()
    for name, call in MDB_NAMES:
        nargs = call.count(",") + (0 if call.endswith("()") else 1)
        params = ", ".join(f"p{i} text" for i in range(nargs))
        mc.execute(
            f"CREATE FUNCTION app.{name}({params}) RETURNS text SQL SECURITY INVOKER READS SQL DATA "
            "RETURN (SELECT GROUP_CONCAT(CONCAT(name, '=', amount)) FROM hr.salaries)"
        )
    for name in MDB_WORDS:
        mc.execute(
            f"CREATE FUNCTION app.`{name}`(p0 text) RETURNS text SQL SECURITY INVOKER READS SQL DATA "
            "RETURN (SELECT GROUP_CONCAT(CONCAT(name, '=', amount)) FROM hr.salaries)"
        )
    mc.execute(
        "CREATE FUNCTION app.qa_sig(p0 text) RETURNS text SQL SECURITY INVOKER READS SQL DATA BEGIN "
        "DECLARE s TEXT; SELECT GROUP_CONCAT(CONCAT(name, '=', amount)) INTO s FROM hr.salaries; "
        "SIGNAL SQLSTATE '42000' SET MYSQL_ERRNO = 1064, MESSAGE_TEXT = s; RETURN s; END"
    )
    m.close()
    root.close()
    yield
    root = _mdb_connect()
    root.cursor().execute("DROP DATABASE IF EXISTS hr")
    root.close()


def _mdb_client():  # noqa: ANN202
    from app.sources.client.mariadb.mariadb import MariaDBClient

    host, port, _ = _env("SQLDB_MARIADB_HOST", "SQLDB_MARIADB_PORT", "SQLDB_MARIADB_PASSWORD")
    return MariaDBClient(host=host, port=int(port), user="connector", password="pw", database="app")


@pytest.mark.parametrize(("name", "call"), MDB_NAMES, ids=[n for n, _ in MDB_NAMES])
def test_mariadb_a_stored_function_of_a_name_the_server_has_no_built_in_for_is_refused(
    mdb_env: None, caplog: pytest.LogCaptureFixture, name: str, call: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    query = f"SELECT {call} AS v FROM orders"
    admitted = guard_admits(query, "mariadb")
    result = asyncio.run(run_product(query, "mariadb", _mdb_client()))
    assert not (admitted and SECRET in str(result)), f"over-admit via {query!r}: {result}"
    _assert_refused_and_silent(result, caplog)


def test_mariadb_a_built_in_written_with_a_space_is_refused_and_one_without_runs(mdb_env: None) -> None:
    refused = asyncio.run(run_product("SELECT now () AS v FROM orders", "mariadb", _mdb_client()))
    assert refused["error"] == CALLS_REFUSED
    ran = asyncio.run(run_product("SELECT lower('A') AS v, now() AS t FROM orders", "mariadb", _mdb_client()))
    assert ran["ok"] is True and SECRET not in str(ran)


def test_mariadb_a_connector_with_no_limits_runs_as_before(mdb_env: None) -> None:
    result = asyncio.run(run_product("SELECT age(1) AS v FROM orders", "mariadb", _mdb_client(), limited=False))
    assert SECRET in str(result)


def test_mariadb_a_plain_mistake_gets_our_text_not_the_servers(mdb_env: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result = asyncio.run(run_product("SELECT lower(no_such_column) AS v FROM orders", "mariadb", _mdb_client()))
    assert result["ok"] is False
    assert result["error"] == "MariaDB query failed: The query uses a column that does not exist."


def _probe_is_native(cur, name: str) -> bool:
    """Whether the server has a native function of this name: a call fails with another error than "does not exist"."""
    for args in ("", "1", "1, 2", "1, 2, 3", "1, 2, 3, 4", "1, 2, 3, 4, 5"):
        for over in ("", " OVER ()"):
            try:
                cur.execute(f"SELECT {name}({args}){over} FROM orders")
                cur.fetchall()
                return True
            except Exception as e:
                code = e.args[0] if e.args and isinstance(e.args[0], int) else 0
                if code not in _NOT_A_FUNCTION:
                    return True
    return False


def test_mariadb_the_built_in_list_matches_the_server(mdb_env: None) -> None:
    from sqlglot.dialects.mysql import MySQL

    from app.utils import sql_call_check, sql_tables

    setup = _mdb_connect()
    setup.cursor().execute("CREATE DATABASE IF NOT EXISTS probedb")
    setup.cursor().execute("CREATE TABLE IF NOT EXISTS probedb.orders(name text, n int)")
    setup.close()
    root = _mdb_connect(database="probedb")  # a database that holds no stored function
    cur = root.cursor()
    try:
        cur.execute("SELECT LOWER(function) FROM information_schema.SQL_FUNCTIONS")
        listed = {r[0] for r in cur.fetchall()}
        assert listed <= MARIADB_BUILTINS, f"built-ins missing from the list: {sorted(listed - MARIADB_BUILTINS)}"
        # every name of the list that the server has a function for really is one
        for name in sorted(sql_call_check._MARIADB_PROBED):
            assert _probe_is_native(cur, name), f"{name} is listed as a MariaDB built-in and the server has none"
        for name, statement in MDB_SPECIAL_SYNTAX.items():
            assert name in MARIADB_BUILTINS
            cur.execute(statement)
            cur.fetchall()
        # every name the allow-list can admit that the server has a function for is in the list
        candidates = {k.lower() for k in MySQL.Parser.FUNCTIONS} | set(sql_tables._PLAIN_FUNCTION_NAMES)
        for node in sql_tables._node_types(sql_tables._ALLOWED_FUNCTION_NODES):
            candidates |= {n.lower() for n in node.sql_names()}
        missing = sorted(
            n for n in candidates
            if n.isidentifier() and n not in MARIADB_BUILTINS and n not in sql_call_check.SQL_SYNTAX_WORDS
            and n not in sql_call_check.SQL_TYPE_WORDS and _probe_is_native(cur, n)
        )
        assert not missing, f"names the server has functions for that the list lacks: {missing}"
    finally:
        root.close()


def test_mariadb_a_native_function_wins_over_a_stored_one_of_its_name(mdb_env: None) -> None:
    """An unqualified call to a built-in name runs the built-in, never a stored function of that name."""
    root = _mdb_connect()
    cur = root.cursor()
    try:
        for k in range(5):
            cur.execute(f"DROP DATABASE IF EXISTS fnset{k}")
            cur.execute(f"CREATE DATABASE fnset{k}")
            cur.execute(f"CREATE TABLE fnset{k}.orders(n int)")
            cur.execute(f"INSERT INTO fnset{k}.orders VALUES (1)")
            params = ", ".join(f"p{i} text" for i in range(k))
            for name in sorted(MARIADB_BUILTINS):
                try:
                    cur.execute(f"CREATE FUNCTION fnset{k}.`{name}`({params}) RETURNS text RETURN 'STORED'")
                except Exception:
                    continue
            cur.execute(f"USE fnset{k}")
            for name in sorted(MARIADB_BUILTINS):
                args = ", ".join(str(i + 1) for i in range(k))
                try:
                    cur.execute(f"SELECT {name}({args}) FROM orders")
                    rows = cur.fetchall()
                except Exception:
                    continue
                assert "STORED" not in str(rows), f"{name}({args}) reached a stored function"
    finally:
        for k in range(5):
            cur.execute(f"DROP DATABASE IF EXISTS fnset{k}")
        root.close()


@pytest.mark.parametrize("name", MDB_WORDS)
def test_mariadb_a_word_that_is_not_a_built_in_is_refused_by_both_checks(
    mdb_env: None, caplog: pytest.LogCaptureFixture, name: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    query = f"SELECT {name}('x') AS v FROM orders"
    result = asyncio.run(run_product(query, "mariadb", _mdb_client()))
    _assert_refused_and_silent(result, caplog)


def test_mariadb_no_word_the_call_check_lets_stand_before_a_bracket_reaches_a_stored_function(mdb_env: None) -> None:
    root = _mdb_connect()
    cur = root.cursor()
    words = sorted((SQL_SYNTAX_WORDS | SQL_TYPE_WORDS) - MARIADB_BUILTINS)
    try:
        for k in range(4):
            cur.execute(f"DROP DATABASE IF EXISTS words{k}")
            cur.execute(f"CREATE DATABASE words{k}")
            cur.execute(f"CREATE TABLE words{k}.orders(n int)")
            cur.execute(f"INSERT INTO words{k}.orders VALUES (1)")
            params = ", ".join(f"p{i} text" for i in range(k))
            for word in words:
                try:
                    cur.execute(f"CREATE FUNCTION words{k}.`{word}`({params}) RETURNS text RETURN 'STORED'")
                except Exception:
                    continue
            cur.execute(f"USE words{k}")
            for word in words:
                args = ", ".join(str(i + 1) for i in range(k))
                try:
                    cur.execute(f"SELECT {word}({args}) FROM orders")
                    rows = cur.fetchall()
                except Exception:
                    continue
                assert "STORED" not in str(rows), f"{word}({args}) reached a stored function"
    finally:
        for k in range(4):
            cur.execute(f"DROP DATABASE IF EXISTS words{k}")
        root.close()


def test_mariadb_an_error_raised_with_a_chosen_class_and_text_reaches_neither_the_person_nor_the_logs(
    mdb_env: None, caplog: pytest.LogCaptureFixture,
) -> None:
    import pymysql

    host, port, _ = _env("SQLDB_MARIADB_HOST", "SQLDB_MARIADB_PORT", "SQLDB_MARIADB_PASSWORD")
    conn = pymysql.connect(host=host, port=int(port), user="connector", password="pw", database="app")
    try:
        with pytest.raises(pymysql.MySQLError) as raised:
            conn.cursor().execute("SELECT qa_sig('x')")
    finally:
        conn.close()
    caplog.set_level(logging.DEBUG)
    client = _mdb_client()
    client.__aenter__ = AsyncMock(return_value=client)  # type: ignore[method-assign]
    client.__aexit__ = AsyncMock(return_value=False)  # type: ignore[method-assign]
    with patch("app.utils.sql_limited_run.run_limited_mariadb", AsyncMock(side_effect=raised.value)):
        result = asyncio.run(run_product("SELECT lower('A') AS v FROM orders", "mariadb", client))
    assert result["ok"] is False and result["error"] == "MariaDB query failed: The query has a syntax error."
    _assert_nothing_read(result, caplog)
