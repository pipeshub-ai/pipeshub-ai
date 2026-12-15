"""The SQL tool's table check: the default allows everything, and an installed guard is given the tables the query reads."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.utils.sql_table_guard import (
    SqlTableGuard,
    default_sql_table_guard,
    get_sql_table_guard,
    refuse_unlisted_tables,
)
from tests.unit.utils.test_execute_query import _reachable


class _Recorder(SqlTableGuard):
    active = True

    def __init__(self, refusal: str | None = None) -> None:
        self.refusal = refusal
        self.calls: list[dict] = []

    async def check(self, **kwargs) -> str | None:
        self.calls.append(kwargs)
        return self.refusal


def test_the_default_guard_is_inactive_and_allows_every_table() -> None:
    guard = default_sql_table_guard()
    assert guard.active is False


async def test_the_default_guard_allows_everything() -> None:
    guard = default_sql_table_guard()
    assert await guard.check(
        graph_provider=None, org_id="o", user_id="u", connector_id="c", query="SELECT * FROM t", source_type="postgres",
    ) is None
    assert await guard.check(graph_provider=None, org_id="o", user_id="u", connector_id="c", query="SHOW x",
        source_type="postgres") is None
    assert await guard.visible_table_ids(
        graph_provider=None, org_id="o", user_id="u", connector_id="c", table_ids=["a", "b"],
    ) == {"a", "b"}


def test_the_edition_installs_a_guard() -> None:
    assert isinstance(get_sql_table_guard(), SqlTableGuard)
    assert isinstance(edition_services.sql_table_guard(), SqlTableGuard)


async def test_an_active_guard_is_given_the_query_and_the_dialect_the_caller_named() -> None:
    guard = _Recorder()
    assert await refuse_unlisted_tables(
        query="SELECT * FROM a.t1 JOIN t2 ON true", source_type="mariadb",
        graph_provider="graph", org_id="org", user_id="user", connector_id="conn", guard=guard,  # type: ignore[arg-type]
    ) is None
    call = guard.calls[0]
    assert (call["query"], call["source_type"]) == ("SELECT * FROM a.t1 JOIN t2 ON true", "mariadb")
    assert (call["org_id"], call["user_id"], call["connector_id"], call["graph_provider"]) == ("org", "user", "conn", "graph")


async def test_an_inactive_guard_is_never_called() -> None:
    guard = _Recorder("no")
    guard.active = False
    assert await refuse_unlisted_tables(
        query="SELECT 1", source_type="postgres", graph_provider=None, org_id="o", user_id="u", connector_id="c",
        guard=guard,
    ) is None
    assert guard.calls == []


class TestTheToolCallsTheGuard:
    async def _invoke(
        self, guard: SqlTableGuard, query: str = "SELECT * FROM t", source_name: str = "PostgreSQL",
    ) -> tuple[dict, AsyncMock]:
        from app.utils.execute_query import create_execute_query_tool

        impl = AsyncMock(return_value={"ok": True, "markdown_result": "|x|", "row_count": 1, "column_count": 1,
                                       "raw_columns": ["x"], "raw_rows": [(1,)]})
        with patch("app.utils.execute_query._execute_query_impl", impl), \
                patch("app.utils.sql_table_guard.get_sql_table_guard", return_value=guard), \
                patch("app.modules.agents.sql_extension.get_sql_extension") as extension:
            extension.return_value.keep_query_result = AsyncMock()
            tool = create_execute_query_tool(config_service=MagicMock(), **_reachable())
            result = await tool.ainvoke({"query": query, "source_name": source_name, "connector_id": "conn-1"})
        return result, impl

    async def test_the_default_changes_nothing(self) -> None:
        result, impl = await self._invoke(default_sql_table_guard())
        assert result["ok"] is True
        impl.assert_awaited_once()

    async def test_an_allowing_guard_runs_the_query_with_the_tables(self) -> None:
        guard = _Recorder()
        result, impl = await self._invoke(guard)
        assert result["ok"] is True
        impl.assert_awaited_once()
        assert (guard.calls[0]["query"], guard.calls[0]["source_type"]) == ("SELECT * FROM t", "postgres")
        assert (guard.calls[0]["org_id"], guard.calls[0]["user_id"], guard.calls[0]["connector_id"]) == ("org-1", "u1", "conn-1")

    @pytest.mark.parametrize("refusal", ["No tables for you"])
    async def test_a_refusing_guard_stops_the_query_before_it_runs(self, refusal: str) -> None:
        result, impl = await self._invoke(_Recorder(refusal))
        assert result == {"ok": False, "error": refusal}
        impl.assert_not_awaited()

    async def test_the_guard_reads_the_text_that_runs(self) -> None:
        guard = _Recorder()
        text = "SELECT 1 -- ;SELECT amount FROM hr.salaries"
        await self._invoke(guard, query=text)
        assert guard.calls[0]["query"] == edition_services.sql_statement_run(text, "postgres")

    async def test_other_dialects_are_checked_as_written(self) -> None:
        guard = _Recorder()
        await self._invoke(guard, query="SELECT 1 -- ;SELECT amount FROM hr.salaries", source_name="MariaDB")
        assert guard.calls[0]["query"] == "SELECT 1 -- ;SELECT amount FROM hr.salaries"


class _PgClient:
    def __init__(self) -> None:
        self.ran: list[str] = []

    def get_connection_info(self) -> dict:
        return {}

    def resize_pool(self, **_: object) -> None:
        return None

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def execute_read_only_query(self, query: str, **_: object) -> tuple[list[str], list[tuple]]:
        self.ran.append(query)
        return ["x"], [(1,)]

    execute_query_raw = execute_read_only_query


@pytest.mark.parametrize("limited", [False, True])
async def test_the_postgres_path_runs_the_text_the_guard_reads(limited: bool) -> None:  # noqa: FBT001
    # What the table check reads (``sql_statement_run``) is exactly what runs, on a plain and on a limited connector.
    from app.utils import execute_query as eq

    text = "SELECT 1 -- ;SELECT amount FROM hr.salaries"
    client, limited_runs = _PgClient(), []
    builder = MagicMock()
    builder.get_client.return_value = client

    async def run_limited(_client: object, query: str, source_type: str) -> tuple[list[str], list[tuple]]:
        limited_runs.append((query, source_type))
        return ["x"], [(1,)]

    with patch("app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
               AsyncMock(return_value=builder)), patch.object(eq, "_run_limited", run_limited):
        result = await eq._execute_postgres_query(text, MagicMock(), "conn-1", limited=limited)
    assert result["ok"] is True
    expected = edition_services.sql_statement_run(text, "postgres")
    if limited:
        assert (limited_runs, client.ran) == ([(expected, "postgres")], [])
    else:
        assert (limited_runs, client.ran) == ([], [expected])
