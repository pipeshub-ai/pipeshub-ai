"""A function or operator a query calls must be the database's own on a connector that limits tables.

The names come from the query text itself (not from the parse tree), the PostgreSQL check runs in the query's own
transaction, and a connector with no limits runs every query as before.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.utils import sql_call_check
from app.utils.sql_call_check import (
    CALLS_REFUSED,
    GENERIC_ERROR,
    POSTGRES_SEARCH_PATH,
    refused_calls,
    safe_error_text,
)
from app.utils.sql_table_guard import SqlTableGuard
from app.utils.sql_tables import (
    called_names,
    parse_query_tables,
    unqualified_table_spans,
)


class _Limiting(SqlTableGuard):
    active = True


def _names(query: str, source: str = "postgres") -> frozenset[str]:
    calls = called_names(query, source)
    assert calls is not None
    return calls.names


# ----- names come from the text -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "strpos", "lpad", "rpad", "ltrim", "rtrim", "btrim", "to_char", "to_date", "to_timestamp", "date_trunc",
        "date_part", "mod", "log10", "log2", "position", "like", "now", "string_agg", "generate_series", "unnest",
        "instr", "locate", "charindex", "lower", "count", "age", "initcap", "split_part",
    ],
)
def test_a_call_is_listed_under_the_name_the_text_writes(name: str) -> None:
    assert name in _names(f"SELECT {name}(a, 1) FROM t")


def test_a_name_is_folded_the_way_each_database_folds_it() -> None:
    assert _names("SELECT STRPOS(a, 1), Lower(a)") == {"strpos", "lower"}
    assert _names('SELECT "Age"(a), AGE(b)') == {"Age", "age"}
    assert _names("SELECT lower(a)", "snowflake") == {"LOWER"}
    assert _names("SELECT Lower(a)", "mariadb") == {"lower"}


def test_a_quoted_name_is_listed_and_marked_quoted() -> None:
    calls = called_names('SELECT "strpos"(a, 1), `x`(1)', "mariadb")
    assert calls is not None and {"strpos", "x"} <= calls.quoted


def test_a_name_with_white_space_or_a_comment_before_the_bracket_is_marked_spaced() -> None:
    calls = called_names("SELECT now (), lower/**/(a), upper(b)", "mariadb")
    assert calls is not None
    assert calls.names == {"now", "lower", "upper"} and calls.spaced == {"now", "lower"}


def test_names_inside_strings_and_comments_are_not_calls() -> None:
    assert _names("SELECT 'strpos(1)' AS a, \"x\" -- lpad(1)\n /* mod(2) */ FROM t") == frozenset()


def test_a_text_that_is_not_read_the_plain_way_lists_nothing() -> None:
    assert called_names("SELECT 1 --;SELECT 2", "postgres") is None
    # A call the plain text would list: None here is the lexing refusal, not a text with no calls.
    assert "strpos" in _names("SELECT strpos(a, 'x') FROM t")
    assert called_names("SELECT strpos(a, 'x') FROM t --;SELECT 2", "postgres") is None
    assert called_names("SELECT lower(a) FROM t", "oracle") is None
    assert called_names("SELECT $$x$$", "postgres") is None


# ----- tables written with their schema ---------------------------------------------------------------------------


def _spans(query: str) -> list[tuple[str, int]]:
    spans = unqualified_table_spans(query, "postgres")
    assert spans is not None
    return [(t.name, off) for t, off in spans]


def test_every_table_written_without_a_schema_is_found_with_its_offset() -> None:
    query = "SELECT * FROM orders o JOIN sales.items i ON true JOIN \"My T\" ON true WHERE EXISTS (SELECT 1 FROM Notes)"
    assert _spans(query) == [
        ("orders", query.index("orders")), ("My T", query.index('"My T"')), ("Notes", query.index("Notes")),
    ]


def test_a_with_query_is_not_a_table() -> None:
    query = "WITH t AS (SELECT * FROM orders) SELECT * FROM t JOIN u ON true"
    assert [name for name, _ in _spans(query)] == ["orders", "u"]


def test_a_table_with_a_schema_or_a_function_row_source_is_left_alone() -> None:
    assert _spans("SELECT * FROM public.orders, generate_series(1, 2)") == []


def test_a_text_that_is_not_read_the_plain_way_has_no_offsets() -> None:
    assert unqualified_table_spans("SELECT * FROM orders --x", "postgres") is None
    assert unqualified_table_spans("SELECT 1", "oracle") is None


def test_the_offsets_let_a_caller_write_the_schema_and_nothing_else() -> None:
    query = "SELECT o.a FROM orders o, \"Odd\" WHERE o.b = 'orders'"
    out = query
    for _name, off in reversed(_spans(query)):
        out = out[:off] + '"s".' + out[off:]
    assert out == "SELECT o.a FROM \"s\".orders o, \"s\".\"Odd\" WHERE o.b = 'orders'"
    parsed = parse_query_tables(out, "postgres")
    assert parsed is not None and {(t.schema, t.name) for t in parsed.tables} == {("s", "orders"), ("s", "Odd")}


@pytest.mark.parametrize("name", ["unnest", "array", "explode", "generate_series", "struct"])
def test_the_table_check_does_not_admit_a_function_mariadb_has_no_built_in_for(name: str) -> None:
    parsed = parse_query_tables(f"SELECT {name}(a) FROM t", "mariadb")
    assert parsed is None or parsed.functions
    assert refused_calls(f"SELECT {name}(a) FROM t", "mariadb") == CALLS_REFUSED


# ----- the PostgreSQL path ----------------------------------------------------------------------------------------


def _client(*, rows: list | Exception | None = None) -> MagicMock:
    client = MagicMock()
    client.resize_pool = MagicMock()
    client.connect = AsyncMock()
    client.close = AsyncMock()
    client.get_connection_info.return_value = {"host": "h", "port": 5432, "database": "d", "user": "u"}

    async def run(statement: str, **_kwargs: object) -> tuple[list[str], list[tuple]]:
        if isinstance(rows, Exception):
            raise rows
        return ["a"], rows if rows is not None else [("x",)]  # type: ignore[return-value]

    client.execute_query_raw = AsyncMock(side_effect=run)
    client.execute_read_only_query = AsyncMock(side_effect=run)
    return client


_LIMITED_CALLS: list[tuple[str, list]] = []


async def _run(client: MagicMock, *, limited: bool, query: str = "SELECT lower(a) FROM public.t") -> dict:
    from app.utils.execute_query import _execute_postgres_query

    _LIMITED_CALLS.clear()

    async def limited_runner(_client: object, text: str, relations: list, **_kwargs: object):  # noqa: ANN202
        _LIMITED_CALLS.append((text, list(relations)))
        return await client.execute_read_only_query(text, timeout_s=1)

    builder = MagicMock()
    builder.get_client.return_value = client
    with patch(
        "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
        new_callable=AsyncMock, return_value=builder,
    ), patch("app.utils.sql_limited_run.run_limited_postgres", side_effect=limited_runner):
        return await _execute_postgres_query(query, MagicMock(), "conn-1", limited=limited)


def _query_call(client: MagicMock):  # noqa: ANN202
    calls = [*client.execute_read_only_query.await_args_list, *client.execute_query_raw.await_args_list]
    assert len(calls) == 1, "the query runs once"
    return calls[0]


async def test_a_limited_connector_runs_its_query_through_the_checked_transaction_with_the_tables_it_reads() -> None:
    client = _client()
    result = await _run(client, limited=True, query='SELECT strpos(name, 1) || 1 FROM public.t JOIN "S"."T2" ON true')
    assert result["ok"] is True
    assert _LIMITED_CALLS == [(
        'SELECT strpos(name, 1) || 1 FROM public.t JOIN "S"."T2" ON true', [("public", "t"), ("S", "T2")],
    )]
    assert POSTGRES_SEARCH_PATH == "pg_catalog, pg_temp"


async def test_a_limited_query_naming_a_table_without_its_schema_gets_the_text_that_says_to_write_it() -> None:
    from app.utils.sql_call_check import UNQUALIFIED_TABLES
    from app.utils.sql_limited_run import TablesUnqualified

    client = _client(rows=TablesUnqualified())
    result = await _run(client, limited=True, query="SELECT a FROM t")
    assert result == {"ok": False, "error": UNQUALIFIED_TABLES}


async def test_a_connector_with_no_limits_runs_exactly_as_before() -> None:
    client = _client()
    result = await _run(client, limited=False, query="SELECT strpos(name, 1) || 'x' FROM t")
    assert result["ok"] is True
    assert _LIMITED_CALLS == []
    _query_call(client)  # the plain path, exactly once


async def test_an_installed_guard_does_not_turn_the_check_on_by_itself() -> None:
    """The check follows the connector's limits, not whether a guard is installed (a guard always is, in some editions)."""
    from app.utils.execute_query import _execute_query_impl

    seen: dict = {}

    async def fake(**kwargs: object) -> dict:
        seen.update(kwargs)
        return {"ok": True, "columns": ["a"], "rows": [("x",)]}

    with patch("app.utils.execute_query._execute_postgres_query", side_effect=fake), \
            patch("app.utils.sql_table_guard.get_sql_table_guard", return_value=_Limiting()):
        await _execute_query_impl(
            query="SELECT lower(a) FROM t", source_name="PostgreSQL", config_service=MagicMock(), connector_instance_id="c",
        )
    assert seen["limited"] is False


async def test_a_refusing_cast_check_refuses_the_query() -> None:
    from app.utils.sql_limited_run import CallsRefused

    result = await _run(_client(rows=CallsRefused()), limited=True)
    assert result == {"ok": False, "error": CALLS_REFUSED}


async def test_a_relation_check_that_refuses_gives_the_fixed_text_of_the_objects() -> None:
    from app.utils.sql_call_check import OBJECTS_REFUSED
    from app.utils.sql_limited_run import RelationsRefused

    result = await _run(_client(rows=RelationsRefused()), limited=True)
    assert result == {"ok": False, "error": OBJECTS_REFUSED}


async def test_a_limited_query_whose_tables_cannot_be_resolved_is_refused_before_it_reaches_the_database() -> None:
    from app.utils.sql_call_check import OBJECTS_REFUSED

    client = _client()
    result = await _run(client, limited=True, query="SELECT * FROM information_schema.tables")
    assert result == {"ok": False, "error": OBJECTS_REFUSED} and _LIMITED_CALLS == []


class _PgError(Exception):
    def __init__(self, text: str, sqlstate: str) -> None:
        super().__init__(text)
        self.sqlstate = sqlstate


async def test_a_limited_connector_returns_our_text_for_the_class_and_logs_the_class_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result = await _run(_client(rows=_PgError("read:ceo=900000", "42601")), limited=True)
    assert result["error"] == "PostgreSQL query failed: The query has a syntax error."
    assert "900000" not in caplog.text and "ceo" not in caplog.text
    assert "_PgError" in caplog.text
    assert not any(r.exc_info for r in caplog.records if r.levelno >= logging.ERROR)


async def test_a_class_without_a_text_of_ours_gets_the_generic_one(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result = await _run(_client(rows=_PgError("read:ceo=900000", "P0001")), limited=True)
    assert result["error"] == GENERIC_ERROR
    assert "900000" not in caplog.text and "900000" not in str(result)


async def test_a_connector_with_no_limits_keeps_its_error_text() -> None:
    result = await _run(_client(rows=_PgError("some detail", "P0001")), limited=False)
    assert "some detail" in result["error"]


def test_the_text_of_an_error_is_never_used() -> None:
    assert safe_error_text(_PgError("read:x", "42703"), "postgres") == "The query uses a column that does not exist."
    assert "read:x" not in (safe_error_text(_PgError("read:x", "42703"), "postgres") or "")
    assert safe_error_text(_PgError("read:x", "P0001"), "postgres") is None
    assert safe_error_text(RuntimeError("boom"), "postgres") is None
    assert safe_error_text(Exception(1064, "ceo=900000"), "mariadb") == "The query has a syntax error."
    assert safe_error_text(type("E", (Exception,), {"errno": 1054})("no column"), "mariadb") == "The query uses a column that does not exist."
    assert safe_error_text(Exception(1644, "stored function raised"), "mariadb") is None
    assert safe_error_text(Exception("x"), "snowflake") is None


# ----- MariaDB and Snowflake --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    ["age(1)", "btrim('x')", "trunc(1)", "clock_timestamp()", "make_date(1, 1)", "to_json(1)", "strpos('a', 'b')",
     "initcap('a')", "split_part('a', 'b', 1)", "to_number('1')", "date_trunc('day', a)", "user_fn(1)"],
)
def test_mariadb_refuses_a_name_it_has_no_built_in_for(call: str) -> None:
    assert refused_calls(f"SELECT {call} AS v FROM orders", "mariadb") == CALLS_REFUSED


@pytest.mark.parametrize(
    "query",
    [
        "SELECT lower(a), upper(a), count(*), max(n), coalesce(a, b), ifnull(a, 1), concat(a, b) FROM orders",
        "SELECT now(), curdate(), year(d), date_format(d, '%Y'), round(n, 2), substring(a, 1, 2), left(a, 2) FROM orders",
        "SELECT CAST(n AS decimal(10, 2)), CAST(a AS char(5)) FROM orders WHERE a IN ('x') AND EXISTS (SELECT 1)",
        "SELECT a FROM orders WHERE n IN (1, 2) AND (n > 1 OR n < 0) ORDER BY a LIMIT 5",
        "SELECT row_number() OVER (PARTITION BY a ORDER BY n) FROM orders",
        "SELECT group_concat(a), json_extract(a, '$.x') FROM orders",
    ],
)
def test_mariadb_admits_its_own_functions_written_with_the_bracket_after_the_name(query: str) -> None:
    assert refused_calls(query, "mariadb") is None


@pytest.mark.parametrize("query", ["SELECT now () FROM orders", "SELECT lower/**/(a) FROM orders", "SELECT count (*) FROM orders"])
def test_mariadb_refuses_a_built_in_written_with_space_before_the_bracket(query: str) -> None:
    """With a space, the server reads the name as a stored function of the default database."""
    assert refused_calls(query, "mariadb") == CALLS_REFUSED


def test_mariadb_refuses_a_quoted_call_and_a_text_it_cannot_read() -> None:
    assert refused_calls("SELECT `lower`(a) FROM orders", "mariadb") == CALLS_REFUSED
    assert refused_calls("SELECT 1 /*! , 2 */", "mariadb") == CALLS_REFUSED


def test_snowflake_admits_standard_names_only() -> None:
    assert refused_calls("SELECT lower(a), count(*), CAST(n AS NUMBER(10, 2)) FROM orders", "snowflake") is None
    assert refused_calls("SELECT to_char(a), date_trunc('day', d) FROM orders", "snowflake") == CALLS_REFUSED
    assert refused_calls('SELECT "lower"(a) FROM orders', "snowflake") == CALLS_REFUSED


def test_postgresql_is_checked_by_the_database_not_here() -> None:
    assert refused_calls("SELECT age(a) FROM orders", "postgres") is None


async def _other(source: str, query: str, *, limited: bool, executor_name: str) -> dict:
    import app.utils.execute_query as eq

    builder = MagicMock()
    client = MagicMock()
    client.resize_pool = MagicMock()
    client.get_connection_info.return_value = {}
    client.execute_query_raw = AsyncMock(return_value=(["a"], [("x",)]))
    client.execute_read_only_query = AsyncMock(return_value=(["a"], [("x",)], False))
    client.close = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    builder.get_client.return_value = client
    target = "app.sources.client.mariadb.mariadb.MariaDBClientBuilder.build_from_services"
    with patch(target, new_callable=AsyncMock, return_value=builder):
        return await getattr(eq, executor_name)(query, MagicMock(), "c", limited=limited)


async def test_the_mariadb_executor_refuses_only_on_a_limited_connector() -> None:
    query = "SELECT age(1) AS v FROM orders"
    refused = await _other("mariadb", query, limited=True, executor_name="_execute_mariadb_query")
    assert refused == {"ok": False, "error": CALLS_REFUSED}
    ran = await _other("mariadb", query, limited=False, executor_name="_execute_mariadb_query")
    assert ran["ok"] is True


async def test_the_snowflake_executor_refuses_only_on_a_limited_connector() -> None:
    from app.utils.execute_query import _execute_snowflake_query

    runner = MagicMock()
    runner.run = AsyncMock(return_value=MagicMock(column_names=["a"], rows=[("x",)]))
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=runner)
    ctx.__aexit__ = AsyncMock(return_value=False)
    with patch("app.sources.external.snowflake.warehouse.connector_runner", return_value=ctx):
        refused = await _execute_snowflake_query("SELECT to_char(a) FROM t", MagicMock(), "c", limited=True)
        ran = await _execute_snowflake_query("SELECT to_char(a) FROM t", MagicMock(), "c", limited=False)
    assert refused == {"ok": False, "error": CALLS_REFUSED}
    assert ran["ok"] is True


def test_the_function_lists_cover_what_the_allow_list_can_admit_in_the_checked_dialects() -> None:
    assert {"lower", "count", "now", "coalesce", "date_format", "cast", "extract"} <= sql_call_check.MARIADB_BUILTINS
    assert not {"age", "btrim", "strpos", "initcap", "split_part", "to_number", "to_json"} & sql_call_check.MARIADB_BUILTINS


async def test_the_default_guard_limits_no_connector() -> None:
    assert await SqlTableGuard().limits_tables(graph_provider=None, org_id="o", user_id="u", connector_id="c") is False


async def test_the_default_guard_writes_no_schema() -> None:
    query = "SELECT * FROM orders"
    assert await SqlTableGuard().qualify_tables(
        graph_provider=None, org_id="o", user_id="u", connector_id="c", query=query,
    ) == query
