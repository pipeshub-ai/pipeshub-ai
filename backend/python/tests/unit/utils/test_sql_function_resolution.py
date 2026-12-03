"""A function the table check allows by name must run as the built-in: the PostgreSQL path asks the database."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.utils.sql_table_guard import SqlTableGuard
from app.utils.sql_tables import called_function_names, parse_query_tables


class _Limiting(SqlTableGuard):
    active = True


def test_the_allowed_calls_are_listed_by_name() -> None:
    names = called_function_names("SELECT lower(a), count(*), age(a), public.f(1), ts_stat('x') FROM t", "postgres")
    assert {"age", "count", "lower"} <= set(names)
    assert not {"f", "ts_stat"} & set(names)


@pytest.mark.parametrize(
    ("query", "written"),
    [
        ("SELECT char_length(5)", "char_length"),
        ("SELECT ceiling(5)", "ceiling"),
        ("SELECT pow(5, 2)", "pow"),
    ],
)
def test_a_call_is_listed_under_the_name_it_was_written_with(query: str, written: str) -> None:
    assert written in called_function_names(query, "postgres")


def test_a_text_that_is_not_read_lists_nothing() -> None:
    assert called_function_names("SELECT 1 -- ;SELECT 2\\n", "postgres") == ()
    assert called_function_names("SELECT lower(a) FROM t", "oracle") == ()


def test_a_quoted_call_is_refused_by_the_allow_list_not_probed() -> None:
    parsed = parse_query_tables('SELECT "Age"(a) FROM t', "postgres")
    assert parsed is not None and parsed.functions == ("Age",)
    assert called_function_names('SELECT "Age"(a) FROM t', "postgres") == ()


def _client(probe_rows: list | Exception) -> MagicMock:
    client = MagicMock()
    client.resize_pool = MagicMock()
    client.connect = AsyncMock()
    client.close = AsyncMock()
    client.get_connection_info.return_value = {"host": "h", "port": 5432, "database": "d", "user": "u"}

    async def run(statement: str, **_kwargs: object) -> tuple[list[str], list[tuple]]:
        if "pg_proc" in statement:
            if isinstance(probe_rows, Exception):
                raise probe_rows
            return ["?column?"], probe_rows  # type: ignore[return-value]
        return ["a"], [("x",)]

    client.execute_query_raw = AsyncMock(side_effect=run)
    client.execute_read_only_query = AsyncMock(side_effect=run)
    return client


def _probes(client: MagicMock) -> list[str]:
    return [c.args[0] for c in client.execute_read_only_query.await_args_list if "pg_proc" in c.args[0]]


async def _run(client: MagicMock, guard: SqlTableGuard, query: str = "SELECT lower(a) FROM t") -> dict:
    from app.utils.execute_query import _execute_postgres_query

    builder = MagicMock()
    builder.get_client.return_value = client
    with patch(
        "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
        new_callable=AsyncMock, return_value=builder,
    ), patch("app.utils.sql_table_guard.get_sql_table_guard", return_value=guard):
        return await _execute_postgres_query(query, MagicMock(), "conn-1")


async def test_a_same_named_function_in_a_searched_schema_refuses_the_query() -> None:
    client = _client([(1,)])
    result = await _run(client, _Limiting())
    assert result["ok"] is False
    assert "same-named function" in result["error"]
    probes = _probes(client)
    assert len(probes) == 1 and "'lower'" in probes[0]


async def test_a_database_without_one_runs_the_query() -> None:
    result = await _run(_client([]), _Limiting())
    assert result["ok"] is True


async def test_a_failed_check_refuses_the_query() -> None:
    result = await _run(_client(RuntimeError("boom")), _Limiting())
    assert result["ok"] is False


@pytest.mark.parametrize("query", ["SELECT a FROM t", "SELECT public.lower(a) FROM t"])
async def test_a_query_with_no_allowed_call_by_name_is_not_probed(query: str) -> None:
    client = _client([(1,)])
    result = await _run(client, _Limiting(), query)
    assert result["ok"] is True
    assert _probes(client) == []


async def test_the_default_guard_costs_nothing() -> None:
    client = _client([(1,)])
    result = await _run(client, SqlTableGuard())
    assert result["ok"] is True
    assert _probes(client) == []
