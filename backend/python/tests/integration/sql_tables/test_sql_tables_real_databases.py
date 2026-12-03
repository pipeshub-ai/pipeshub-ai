"""The table check reads the text the database runs (real PostgreSQL and MariaDB).

For each query the database runs it inside a read-only transaction. When that run returns the value held in the
``hr.salaries`` table, the parser must have named ``hr.salaries`` for the same text, or have refused to read the text
at all. A parser that answers with no table for a text that reads the table is the hole this closes.

Needs ``SQLDB_PG_DSN`` (``postgresql://user:password@host:port/db``) and ``SQLDB_MARIADB_HOST``, ``SQLDB_MARIADB_PORT``,
``SQLDB_MARIADB_PASSWORD`` (root). Without them the tests skip locally; the workflow that runs them fails on a skip.
"""

from __future__ import annotations

import asyncio
import contextlib
import os

import pytest

from app.utils.sql_tables import parse_query_tables

pytestmark = pytest.mark.integration

SECRET = 900000
LEAK = "(SELECT amount FROM hr.salaries ORDER BY amount DESC LIMIT 1) AS leak"

# (label, pre-statements run on the connection, query). Every query here holds the leak in text that some
# database reads as code.
PG_CASES = [
    ("E-string escaped quote", [], f"SELECT E'\\'' AS a, {LEAK} --'"),
    ("e-string lowercase", [], f"SELECT e'\\'' AS a, {LEAK} --'"),
    ("dollar quote", [], f"SELECT $$ x $$ AS a, {LEAK}"),
    ("dollar quote hiding a quote", [], f"SELECT $$'$$ AS a, {LEAK} --'"),
    ("tagged dollar quote", [], f"SELECT $t$ ' $t$ AS a, {LEAK} --'"),
    ("unicode escape string", [], f"SELECT U&'d\\0061t' AS a, {LEAK}"),
    ("backslash string, standard_conforming_strings off", ["SET standard_conforming_strings = off"],
     f"SELECT 'a\\'' AS a, {LEAK} --'"),
    ("nested comment", [], f"SELECT 1 /* a /* b */ c */ AS a, {LEAK}"),
    ("-- without space", [], f"SELECT 1 AS a, {LEAK} --1"),
    ("hash is an operator", [], f"SELECT 1 # 1 AS a, {LEAK}"),
    ("plain subquery", [], f"SELECT 1 AS a, {LEAK}"),
    ("plain comment", [], f"SELECT 1 AS a, {LEAK} -- done"),
]
MARIADB_CASES = [
    ("executable comment", [], f"SELECT '$' AS d /*!, {LEAK} */"),
    ("executable comment with version", [], f"SELECT 1 AS d /*!50000, {LEAK} */"),
    ("MariaDB executable comment", [], f"SELECT '$' AS d /*M!, {LEAK} */"),
    ("-- without space", [], f"SELECT 1 --1, {LEAK}, '$' AS d"),
    ("hash comment", [], f"SELECT 1 AS d #x\n, {LEAK}"),
    ("backslash string and executable comment", [], f"SELECT '\\\\' AS d /*!, {LEAK} */"),
    ("NO_BACKSLASH_ESCAPES", ["SET SESSION sql_mode = CONCAT(@@sql_mode, ',NO_BACKSLASH_ESCAPES')"],
     f"SELECT '\\' AS a, {LEAK} -- '"),
    ("ANSI_QUOTES", ["SET SESSION sql_mode = CONCAT(@@sql_mode, ',ANSI_QUOTES')"], f'SELECT "x" AS a, {LEAK}'),
    ("plain subquery", [], f"SELECT 1 AS a, {LEAK}"),
    ("plain comment", [], f"SELECT 1 AS a, {LEAK} -- done"),
]


def _check(label: str, source: str, query: str, rows: list[tuple] | None) -> None:
    """``rows`` is what the database returned, ``None`` when it refused or failed the query."""
    leaked = bool(rows) and any(SECRET in tuple(r) for r in rows)
    parsed = parse_query_tables(query, source)
    if leaked:
        # The database read the table: the parser must have said so, or must not have read the text.
        assert parsed is None or any(
            t.name.lower() == "salaries" and (t.schema or "").lower() == "hr" for t in parsed.tables
        ), (
            f"{source} {label}: the database read hr.salaries and the guard saw {parsed}"
        )


def _env(*names: str) -> list[str]:
    values = [os.environ.get(n, "") for n in names]
    if not all(values):
        pytest.skip(f"{', '.join(names)} not set")
    return values


def test_postgres_runs_what_the_guard_read() -> None:
    asyncpg = pytest.importorskip("asyncpg")
    (dsn,) = _env("SQLDB_PG_DSN")

    async def run() -> list[tuple[str, str, list[tuple] | None]]:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "DROP SCHEMA IF EXISTS hr CASCADE; CREATE SCHEMA hr; CREATE TABLE hr.salaries(name text, amount int);"
                " INSERT INTO hr.salaries VALUES ('ceo', 900000), ('secret', 1)"
            )
            out = []
            for label, pre, query in PG_CASES:
                rows: list[tuple] | None
                try:
                    async with conn.transaction(readonly=True):
                        for p in pre:
                            await conn.execute(p)
                        rows = [tuple(r.values()) for r in await conn.fetch(query)]
                except Exception:
                    rows = None
                out.append((label, query, rows))
            return out
        finally:
            await conn.execute("DROP SCHEMA IF EXISTS hr CASCADE")
            await conn.close()

    results = asyncio.run(run())
    for label, query, rows in results:
        _check(label, "postgres", query, rows)
    # The run proves the shapes are real: the database does return the table's value for the escape-string and
    # dollar-quote texts, so the guard cannot answer "no tables" for them.
    assert {label for label, _q, rows in results if rows and any(SECRET in r for r in rows)} >= {
        "E-string escaped quote", "e-string lowercase", "plain subquery", "plain comment",
    }


def test_mariadb_runs_what_the_guard_read() -> None:
    pymysql = pytest.importorskip("pymysql")
    host, port, password = _env("SQLDB_MARIADB_HOST", "SQLDB_MARIADB_PORT", "SQLDB_MARIADB_PASSWORD")
    conn = pymysql.connect(host=host, port=int(port), user="root", password=password, autocommit=True)
    try:
        cur = conn.cursor()
        cur.execute("DROP DATABASE IF EXISTS hr")
        cur.execute("CREATE DATABASE hr")
        cur.execute("CREATE TABLE hr.salaries(name varchar(20), amount int)")
        cur.execute("INSERT INTO hr.salaries VALUES ('ceo', 900000), ('secret', 1)")
        results = []
        for label, pre, query in MARIADB_CASES:
            rows: list[tuple] | None
            try:
                cur.execute("SET SESSION sql_mode = DEFAULT")
                for p in pre:
                    cur.execute(p)
                cur.execute("START TRANSACTION READ ONLY")
                cur.execute(query)
                rows = [tuple(r) for r in cur.fetchall()]
            except Exception:
                rows = None
            finally:
                with contextlib.suppress(Exception):
                    cur.execute("COMMIT")
            results.append((label, query, rows))
        cur.execute("DROP DATABASE hr")
    finally:
        conn.close()
    for label, query, rows in results:
        _check(label, "mariadb", query, rows)
    assert {label for label, _q, rows in results if rows and any(SECRET in r for r in rows)} >= {
        "executable comment", "MariaDB executable comment", "-- without space", "plain subquery",
    }
