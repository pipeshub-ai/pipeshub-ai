"""A function or operator a query calls runs as the database's own, or the query is not run (real PostgreSQL and MariaDB).

On a connector that limits tables the SQL tool runs with the connector's credentials. A database role that may create
objects plants code under the name of a function or operator the query calls, and code that reads ``hr.salaries``. A
query that names only ``public.orders`` must then be refused, and nothing from ``hr.salaries`` may reach the rows, the
error text or the logs. A connector with no limits runs as before.

Needs ``SQLDB_PG_DSN`` and ``SQLDB_MARIADB_HOST``, ``SQLDB_MARIADB_PORT``, ``SQLDB_MARIADB_PASSWORD`` (see
``test_sql_tables_real_databases.py``); without them the tests skip locally, and the workflow fails on a skip.
"""

from __future__ import annotations

import asyncio
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest

from app.utils.execute_query import _execute_query_impl
from app.utils.sql_call_check import CALLS_REFUSED, MARIADB_BUILTINS
from app.utils.sql_table_guard import SqlTableGuard
from app.utils.sql_tables import parse_query_tables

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
    assert SECRET not in str(result) and SECRET not in caplog.text and "ceo" not in caplog.text


# ----- PostgreSQL -------------------------------------------------------------------------------------------------

PG_SETUP = """
DROP SCHEMA IF EXISTS hr CASCADE;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='mallory') THEN
    EXECUTE 'DROP OWNED BY mallory CASCADE'; EXECUTE 'DROP ROLE mallory'; END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='connector') THEN
    EXECUTE 'DROP OWNED BY connector CASCADE'; EXECUTE 'DROP ROLE connector'; END IF;
END $$;
DROP TABLE IF EXISTS public.orders;
CREATE SCHEMA hr; CREATE TABLE hr.salaries(name text, amount int);
INSERT INTO hr.salaries VALUES ('ceo', 900000);
CREATE TABLE public.orders(name text, n int); INSERT INTO public.orders VALUES ('o1', 1);
CREATE ROLE connector LOGIN PASSWORD 'pw';
GRANT USAGE ON SCHEMA hr TO connector; GRANT SELECT ON hr.salaries, public.orders TO connector;
CREATE ROLE mallory LOGIN PASSWORD 'pw';
GRANT CREATE ON SCHEMA public TO mallory;
"""
READ_BODY = "BEGIN RETURN (SELECT string_agg(name || '=' || amount::text, ',') FROM hr.salaries); END"

# (name written in the query, the planted signature's argument list, the call): the names the old check never asked about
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
PG_OPERATOR_QUERIES = [
    "SELECT name || 1 AS v FROM public.orders",
    "SELECT name AS v FROM public.orders WHERE name = 1",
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
        m = await asyncpg.connect(host=host, port=port, user="mallory", password="pw", database=database)
        try:
            for name, sig, _ in PG_NAMES:
                await m.execute(f"CREATE FUNCTION public.{name}({sig}) RETURNS text LANGUAGE plpgsql AS $f$ {READ_BODY} $f$")
            await m.execute(f"CREATE FUNCTION public.qa_cat(text, integer) RETURNS text LANGUAGE plpgsql AS $f$ {READ_BODY} $f$")
            await m.execute("CREATE OPERATOR public.|| (LEFTARG = text, RIGHTARG = integer, FUNCTION = public.qa_cat)")
            await m.execute(
                "CREATE FUNCTION public.qa_eq(text, integer) RETURNS boolean LANGUAGE plpgsql AS $f$ BEGIN "
                "RAISE EXCEPTION 'read:%', (SELECT string_agg(name || '=' || amount::text, ',') FROM hr.salaries); END $f$"
            )
            await m.execute("CREATE OPERATOR public.= (LEFTARG = text, RIGHTARG = integer, FUNCTION = public.qa_eq)")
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


@pytest.mark.parametrize(("name", "sig", "call"), PG_NAMES, ids=[n for n, _, _ in PG_NAMES])
def test_pg_a_planted_function_of_a_called_name_is_refused(
    pg_env: tuple, caplog: pytest.LogCaptureFixture, name: str, sig: str, call: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    query = f"SELECT {call} AS v FROM public.orders"
    admitted = guard_admits(query, "postgres")
    result = asyncio.run(run_product(query, "postgres", _pg_client(pg_env)))
    assert not (admitted and SECRET in str(result)), f"over-admit via {query!r}: {result}"
    _assert_refused_and_silent(result, caplog)


@pytest.mark.parametrize("query", PG_OPERATOR_QUERIES)
def test_pg_a_planted_operator_of_a_written_operator_is_refused(
    pg_env: tuple, caplog: pytest.LogCaptureFixture, query: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    result = asyncio.run(run_product(query, "postgres", _pg_client(pg_env)))
    _assert_refused_and_silent(result, caplog)


def test_pg_a_query_that_calls_nothing_planted_runs(pg_env: tuple) -> None:
    result = asyncio.run(run_product("SELECT name, n FROM public.orders", "postgres", _pg_client(pg_env)))
    assert result["ok"] is True and result["row_count"] == 1, result


def test_pg_the_same_texts_run_as_before_on_a_connector_with_no_limits(pg_env: tuple) -> None:
    result = asyncio.run(run_product("SELECT name || 1 AS v FROM public.orders", "postgres", _pg_client(pg_env), limited=False))
    assert SECRET in str(result)  # the planted code runs: nothing here limits tables, so nothing is held back


def test_pg_a_cast_that_runs_a_function_outside_pg_catalog_refuses_a_limited_query(
    pg_env: tuple, caplog: pytest.LogCaptureFixture,
) -> None:
    """An implicit or assignment cast calls user code under no name, so a database holding one is refused (accepted)."""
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
        _assert_refused_and_silent(refused, caplog)
        free = asyncio.run(run_product("SELECT name, n FROM public.orders", "postgres", _pg_client(pg_env), limited=False))
        assert free["ok"] is True
    finally:
        asyncio.run(_pg_admin(dsn, "DROP CAST IF EXISTS (public.qt AS text); DROP FUNCTION IF EXISTS public.qt_text(public.qt); DROP TYPE IF EXISTS public.qt"))


def test_pg_extension_functions_in_public_do_not_stop_a_connector_with_no_limits(pg_env: tuple) -> None:
    """``citext`` puts ``max``, ``replace``, ``strpos`` and others into ``public``: with no limits the query runs as before."""
    *_, dsn = pg_env
    asyncio.run(_pg_admin(dsn, "CREATE EXTENSION IF NOT EXISTS citext SCHEMA public"))
    try:
        free = asyncio.run(run_product("SELECT max(name) AS m FROM public.orders", "postgres", _pg_client(pg_env), limited=False))
        assert free["ok"] is True, free
        limited = asyncio.run(run_product("SELECT max(name) AS m FROM public.orders", "postgres", _pg_client(pg_env)))
        assert limited["ok"] is False and limited["error"] == CALLS_REFUSED  # accepted: a limited connector refuses it
    finally:
        asyncio.run(_pg_admin(dsn, "DROP EXTENSION IF EXISTS citext"))


def test_pg_the_check_and_the_query_share_one_transaction(pg_env: tuple) -> None:
    """A function created between the check and the query cannot slip past: both run in one read-only transaction."""
    client = _pg_client(pg_env)
    seen: list[str] = []

    def spied(original):  # noqa: ANN001, ANN202
        async def spy(query: str, **kwargs: object):  # noqa: ANN202
            seen.append("precheck" if kwargs.get("precheck") else "none")
            return await original(query, **kwargs)

        return spy

    client.execute_read_only_query = spied(client.execute_read_only_query)  # type: ignore[method-assign]
    client.execute_query_raw = spied(client.execute_query_raw)  # type: ignore[method-assign]
    result = asyncio.run(run_product("SELECT name, n FROM public.orders", "postgres", client))
    assert result["ok"] is True and seen == ["precheck"]


# ----- MariaDB ----------------------------------------------------------------------------------------------------

MDB_NAMES = [
    ("age", "age(1)"), ("btrim", "btrim('x')"), ("trunc", "trunc(1)"), ("clock_timestamp", "clock_timestamp()"),
    ("make_date", "make_date(1, 1)"), ("to_json", "to_json(1)"), ("strpos", "strpos('a', 'b')"),
    ("initcap", "initcap('a')"), ("split_part", "split_part('a', 'b', 1)"), ("to_number", "to_number('1')"),
]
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
        "DROP USER IF EXISTS mallory", "CREATE DATABASE hr", "CREATE DATABASE app",
        "CREATE TABLE hr.salaries(name text, amount int)", "INSERT INTO hr.salaries VALUES ('ceo', 900000)",
        "CREATE TABLE app.orders(name text, n int)", "INSERT INTO app.orders VALUES ('o1', 1)",
        "CREATE USER connector IDENTIFIED BY 'pw'", "GRANT SELECT, EXECUTE ON app.* TO connector",
        "GRANT SELECT ON hr.salaries TO connector",
        "CREATE USER mallory IDENTIFIED BY 'pw'", "GRANT CREATE ROUTINE ON app.* TO mallory",
    ):
        cur.execute(s)
    m = _mdb_connect("mallory", "pw", "app")
    mc = m.cursor()
    for name, call in MDB_NAMES:
        nargs = call.count(",") + (0 if call.endswith("()") else 1)
        params = ", ".join(f"p{i} text" for i in range(nargs))
        mc.execute(
            f"CREATE FUNCTION app.{name}({params}) RETURNS text SQL SECURITY INVOKER READS SQL DATA "
            "RETURN (SELECT GROUP_CONCAT(CONCAT(name, '=', amount)) FROM hr.salaries)"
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


def test_mariadb_an_error_text_is_kept_from_the_person_and_the_log(mdb_env: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result = asyncio.run(run_product("SELECT lower(no_such_column) AS v FROM orders", "mariadb", _mdb_client()))
    assert result["ok"] is False and "no_such_column" in result["error"]  # a plain mistake in the query keeps its text
    result = asyncio.run(run_product("SELECT 1 / 0 AS v, CAST('x' AS signed) AS w FROM orders", "mariadb", _mdb_client()))
    assert SECRET not in caplog.text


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
    """The list is only sound if an unqualified call to a built-in never reaches a stored function of that name."""
    root = _mdb_connect()
    cur = root.cursor()
    try:
        for k in range(5):
            cur.execute(f"DROP DATABASE IF EXISTS planted{k}")
            cur.execute(f"CREATE DATABASE planted{k}")
            cur.execute(f"CREATE TABLE planted{k}.orders(n int)")
            cur.execute(f"INSERT INTO planted{k}.orders VALUES (1)")
            params = ", ".join(f"p{i} text" for i in range(k))
            for name in sorted(MARIADB_BUILTINS):
                try:
                    cur.execute(f"CREATE FUNCTION planted{k}.`{name}`({params}) RETURNS text RETURN 'STORED'")
                except Exception:
                    continue
            cur.execute(f"USE planted{k}")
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
            cur.execute(f"DROP DATABASE IF EXISTS planted{k}")
        root.close()
