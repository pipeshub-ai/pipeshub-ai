"""``parse_query_tables`` vouches only for functions on an allow-list of plain scalar and aggregate functions.

A function that reads another relation from a string it is given (``ts_stat``, ``ts_rewrite``, ``query_to_xml``,
``dblink``...) cannot be listed in full, so every function outside the list, every qualified call, every table
function that is not plain, Snowflake's ``TABLE(...)`` and every system schema is reported in ``functions``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.utils import sql_tables
from app.utils.sql_tables import parse_query_tables

LISTED = [
    ("postgres", "SELECT ts_stat('SELECT to_tsvector(''simple'', amount::text) FROM hr.salaries')"),
    ("postgres", "SELECT * FROM ts_stat('SELECT to_tsvector(name) FROM hr.salaries')"),
    ("postgres", "SELECT ts_rewrite('a'::tsquery, 'SELECT name::tsquery, name::tsquery FROM hr.salaries')"),
    ("postgres", "SELECT my_udf(1)"),
    ("postgres", "SELECT public.lower(name) FROM t"),
    ("postgres", "SELECT query_to_xml('select 1', true, true, '')"),
    ("postgres", "SELECT * FROM dblink('dbname=x', 'select 1') AS t(a int)"),
    ("postgres", "SELECT pg_read_file('/etc/passwd')"),
    ("postgres", "SELECT lo_import('/etc/passwd')"),
    ("postgres", "SELECT 'hr.salaries'::regclass"),
    ("postgres", "SELECT a::regclass FROM t"),
    ("postgres", "SELECT CAST('x' AS regproc)"),
    ("postgres", "SELECT a::hr.salaries FROM t"),
    ("postgres", "SELECT * FROM ROWS FROM (generate_series(1, 2))"),
    ("postgres", "SELECT * FROM jsonb_to_recordset('[]') AS x(a int)"),
    ("postgres", "SELECT * FROM information_schema.tables"),
    ("postgres", "SELECT * FROM db.pg_catalog.pg_class"),
    ("snowflake", "SELECT * FROM TABLE(INFORMATION_SCHEMA.QUERY_HISTORY())"),
    ("snowflake", "SELECT * FROM TABLE(RESULT_SCAN('01'))"),
    ("snowflake", "SELECT * FROM TABLE(hr.salaries)"),
    ("snowflake", "SELECT * FROM IDENTIFIER('hr.salaries')"),
    ("snowflake", "SELECT * FROM snowflake.account_usage.query_history"),
    ("mariadb", "SELECT load_file('/etc/passwd')"),
    ("mariadb", "SELECT my_udf(1)"),
    ("mariadb", "SELECT * FROM mysql.user"),
]

PLAIN = [
    ("postgres", "SELECT count(*), sum(a), avg(a), min(a), max(a), coalesce(a, 1), lower(a), upper(a) FROM t"),
    ("postgres", "SELECT date_trunc('day', a), extract(year FROM a), now(), a::date, cast(a AS text) FROM t"),
    ("postgres", "SELECT row_number() OVER (PARTITION BY a ORDER BY b), CASE WHEN a THEN 1 END FROM t"),
    ("postgres", "SELECT * FROM generate_series(1, 3) g, unnest(ARRAY[1, 2]) u"),
    ("postgres", "SELECT * FROM t WHERE EXISTS (SELECT 1 FROM u)"),
    ("snowflake", "SELECT * FROM t, LATERAL FLATTEN(input => a) f"),
    ("snowflake", "SELECT * FROM TABLE(FLATTEN(input => PARSE_JSON('[1]')))"),
    ("mariadb", "SELECT ifnull(a, 1), concat(a, b), now(), group_concat(a) FROM t"),
]


@pytest.mark.parametrize(("source", "query"), LISTED, ids=[f"{s}:{q[:60]}" for s, q in LISTED])
def test_what_the_allow_list_does_not_cover_is_listed(source: str, query: str) -> None:
    parsed = parse_query_tables(query, source)
    assert parsed is not None and parsed.functions, query


@pytest.mark.parametrize(("source", "query"), PLAIN, ids=[f"{s}:{q[:60]}" for s, q in PLAIN])
def test_plain_functions_and_row_sources_are_not_listed(source: str, query: str) -> None:
    parsed = parse_query_tables(query, source)
    assert parsed is not None and parsed.functions == (), (query, parsed)


def test_every_allow_listed_node_exists_in_the_pinned_sqlglot() -> None:
    # A name sqlglot lacks is silently not allowed (fail closed), so a rename would only make queries fail: catch it.
    from sqlglot import exp

    names = (*sql_tables._ALLOWED_FUNCTION_NODES, *sql_tables._PLAIN_TABLE_FUNCTION_NODES)
    assert [n for n in names if not isinstance(getattr(exp, n, None), type)] == []
    assert all(issubclass(getattr(exp, n), exp.Func) for n in sql_tables._ALLOWED_FUNCTION_NODES)


def test_nothing_that_reads_a_relation_is_on_the_allow_list() -> None:
    names = {n.lower() for n in sql_tables._ALLOWED_FUNCTION_NODES} | sql_tables._PLAIN_FUNCTION_NAMES
    for banned in ("anonymous", "xmltable", "jsontable", "tablefromrows", "dblink", "ts_stat", "ts_rewrite",
                   "query_to_xml", "pg_read_file", "lo_import", "result_scan", "get_ddl", "load_file",
                   "current_setting", "set_config"):
        assert banned not in names


def test_sqlglot_is_pinned_to_the_reviewed_release() -> None:
    import sqlglot

    assert sqlglot.__version__ == "27.29.0"
    pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
    lines = [ln.strip() for ln in pyproject.read_text().splitlines() if "sqlglot" in ln]
    assert lines and all(ln.startswith('"sqlglot==27.29.0"') for ln in lines), lines
