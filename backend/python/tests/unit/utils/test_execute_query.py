"""Tests for app.utils.execute_query — SQL query execution tool."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from app.utils.execute_query import (
    ExecuteQueryArgs,
    _detect_source_type,
    _is_keyword_present,
    _is_query_safe,
    _results_to_markdown,
    agent_knowledge_has_sql_connector,
    agent_knowledge_sql_connector_ids,
    has_sql_connector_configured,
    sql_connector_instance_ids,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.utils import execute_query as eq
from app.utils.sql_limits import SQL_MAX_ROWS, SQL_QUERY_TIMEOUT_S


# ===========================================================================
# ExecuteQueryArgs
# ===========================================================================


class TestExecuteQueryArgs:
    def test_valid_args(self):
        args = ExecuteQueryArgs(
            query="SELECT 1",
            source_name="PostgreSQL",
            connector_id="conn-1",
        )
        assert args.query == "SELECT 1"
        assert args.source_name == "PostgreSQL"
        assert args.connector_id == "conn-1"
        assert "Executing SQL query" in args.reason

    def test_custom_reason(self):
        args = ExecuteQueryArgs(
            query="SELECT 1",
            source_name="Snowflake",
            connector_id="conn-2",
            reason="Need row count",
        )
        assert args.reason == "Need row count"

    def test_missing_query_fails(self):
        with pytest.raises(ValidationError):
            ExecuteQueryArgs(source_name="PostgreSQL", connector_id="conn-1")

    def test_missing_source_name_fails(self):
        with pytest.raises(ValidationError):
            ExecuteQueryArgs(query="SELECT 1", connector_id="conn-1")

    def test_missing_connector_id_fails(self):
        with pytest.raises(ValidationError):
            ExecuteQueryArgs(query="SELECT 1", source_name="PostgreSQL")


# ===========================================================================
# _detect_source_type
# ===========================================================================


class TestDetectSourceType:
    def test_postgres_variations(self):
        assert _detect_source_type("PostgreSQL") == "postgres"
        assert _detect_source_type("postgres") == "postgres"
        assert _detect_source_type("POSTGRESQL") == "postgres"
        assert _detect_source_type("My Postgres DB") == "postgres"

    def test_snowflake_variations(self):
        assert _detect_source_type("Snowflake") == "snowflake"
        assert _detect_source_type("snowflake") == "snowflake"
        assert _detect_source_type("SNOWFLAKE") == "snowflake"

    def test_mariadb_variations(self):
        assert _detect_source_type("MariaDB") == "mariadb"
        assert _detect_source_type("mariadb") == "mariadb"
        assert _detect_source_type("MARIADB") == "mariadb"

    def test_unknown_source(self):
        assert _detect_source_type("MySQL") == "unknown"
        assert _detect_source_type("Oracle") == "unknown"
        assert _detect_source_type("") == "unknown"


# ===========================================================================
# _is_keyword_present
# ===========================================================================


class TestIsKeywordPresent:
    def test_keyword_found(self):
        assert _is_keyword_present("DROP", "DROP TABLE users") is True

    def test_keyword_not_found(self):
        assert _is_keyword_present("DROP", "SELECT * FROM table") is False

    def test_keyword_as_substring_not_matched(self):
        assert _is_keyword_present("DROP", "BACKDROP") is False

    def test_keyword_case_sensitive(self):
        assert _is_keyword_present("DROP", "drop table") is False
        assert _is_keyword_present("DROP", "DROP TABLE") is True

    def test_keyword_at_boundaries(self):
        assert _is_keyword_present("SELECT", "SELECT col FROM t") is True
        assert _is_keyword_present("SELECT", "col FROM t SELECT") is True

    def test_multi_word_keyword(self):
        assert _is_keyword_present("INSERT INTO", "INSERT INTO users VALUES (1)") is True
        assert _is_keyword_present("INSERT INTO", "SELECT * FROM users") is False


# ===========================================================================
# _is_query_safe
# ===========================================================================


class TestIsQuerySafe:
    # ---- allowed queries ----

    def test_simple_select(self):
        ok, msg = _is_query_safe("SELECT * FROM users")
        assert ok is True
        assert msg == ""

    def test_select_with_where(self):
        ok, _ = _is_query_safe("SELECT id, name FROM users WHERE id = 1")
        assert ok is True

    def test_show_statement(self):
        ok, _ = _is_query_safe("SHOW TABLES")
        assert ok is True

    def test_describe_statement(self):
        ok, _ = _is_query_safe("DESCRIBE users")
        assert ok is True

    def test_explain_statement(self):
        ok, _ = _is_query_safe("EXPLAIN SELECT * FROM users")
        assert ok is True

    @pytest.mark.parametrize("sql", [
        "EXPLAIN ANALYZE SELECT 1",
        "EXPLAIN ANALYSE SELECT 1",
        "explain   analyse select 1",
        "EXPLAIN (ANALYSE) SELECT 1",
        "EXPLAIN (ANALYZE true) SELECT 1",
        "EXPLAIN (BUFFERS, ANALYSE) SELECT 1",
        "EXPLAIN (FORMAT JSON, ANALYSE) SELECT 1",
        "ANALYSE t",
    ])
    def test_explain_that_executes_is_blocked(self, sql: str) -> None:
        ok, reason = _is_query_safe(sql)
        assert ok is False
        assert "ANALY" in reason

    def test_with_cte(self):
        ok, _ = _is_query_safe("WITH cte AS (SELECT 1) SELECT * FROM cte")
        assert ok is True

    def test_desc_statement(self):
        ok, _ = _is_query_safe("DESC users")
        assert ok is True

    def test_table_statement_postgres(self):
        ok, _ = _is_query_safe("TABLE users")
        assert ok is True

    def test_multiple_read_only_statements(self):
        ok, _ = _is_query_safe("SELECT 1; SELECT 2")
        assert ok is True

    # ---- blocked queries ----

    def test_insert_blocked(self):
        ok, msg = _is_query_safe("INSERT INTO users VALUES (1, 'a')")
        assert ok is False
        assert "INSERT" in msg

    def test_update_blocked(self):
        ok, msg = _is_query_safe("UPDATE users SET name = 'x' WHERE id = 1")
        assert ok is False

    def test_delete_blocked(self):
        ok, msg = _is_query_safe("DELETE FROM users WHERE id = 1")
        assert ok is False

    def test_drop_blocked(self):
        ok, msg = _is_query_safe("DROP TABLE users")
        assert ok is False
        assert "DROP" in msg

    def test_create_blocked(self):
        ok, msg = _is_query_safe("CREATE TABLE t (id INT)")
        assert ok is False
        assert "CREATE" in msg

    def test_alter_blocked(self):
        ok, msg = _is_query_safe("ALTER TABLE users ADD COLUMN age INT")
        assert ok is False

    def test_truncate_blocked(self):
        ok, msg = _is_query_safe("TRUNCATE TABLE users")
        assert ok is False

    def test_grant_blocked(self):
        ok, msg = _is_query_safe("GRANT SELECT ON users TO user1")
        assert ok is False

    def test_exec_blocked(self):
        ok, msg = _is_query_safe("EXEC sp_help")
        assert ok is False

    def test_copy_blocked(self):
        ok, msg = _is_query_safe("COPY users TO '/tmp/out.csv'")
        assert ok is False

    def test_merge_blocked(self):
        ok, msg = _is_query_safe("MERGE INTO target USING source ON ...")
        assert ok is False

    def test_lock_blocked(self):
        ok, msg = _is_query_safe("LOCK TABLE users")
        assert ok is False

    def test_vacuum_blocked(self):
        ok, msg = _is_query_safe("VACUUM users")
        assert ok is False

    def test_commit_blocked(self):
        ok, msg = _is_query_safe("COMMIT")
        assert ok is False

    def test_begin_blocked(self):
        ok, msg = _is_query_safe("BEGIN")
        assert ok is False

    def test_stacked_dangerous_query(self):
        ok, msg = _is_query_safe("SELECT 1; DROP TABLE users")
        assert ok is False
        assert "Multi-statement" in msg or "DROP" in msg

    def test_select_with_insert_inside(self):
        ok, msg = _is_query_safe("SELECT * FROM (INSERT INTO t VALUES (1))")
        assert ok is False

    def test_xp_stored_procedures_blocked(self):
        ok, msg = _is_query_safe("SELECT XP_ cmdshell")
        assert ok is False

    def test_dynamic_sql_blocked(self):
        ok, msg = _is_query_safe("SELECT EXEC( 'DROP TABLE x' )")
        assert ok is False

    def test_unknown_start_blocked(self):
        ok, msg = _is_query_safe("FOOBAR something")
        assert ok is False
        assert "read-only" in msg.lower() or "Blocked" in msg

    def test_empty_query_blocked(self):
        ok, msg = _is_query_safe("")
        assert ok is False

    def test_case_insensitive_blocking(self):
        ok, _ = _is_query_safe("insert into users values (1)")
        assert ok is False

    def test_insert_overwrite_blocked(self):
        ok, msg = _is_query_safe("SELECT * FROM (INSERT OVERWRITE TABLE t SELECT 1)")
        assert ok is False

    def test_snowflake_clone_blocked(self):
        ok, _ = _is_query_safe("CLONE DATABASE db1")
        assert ok is False

    def test_replace_blocked(self):
        ok, _ = _is_query_safe("REPLACE INTO users VALUES (1)")
        assert ok is False

    def test_sp_executesql_blocked(self):
        ok, msg = _is_query_safe("SELECT SP_EXECUTESQL FROM t")
        assert ok is False
        assert "Dynamic SQL" in msg


# ===========================================================================
# _results_to_markdown
# ===========================================================================


class TestResultsToMarkdown:
    def test_no_columns(self):
        result = _results_to_markdown([], [])
        assert "No results" in result

    def test_no_rows(self):
        result = _results_to_markdown(["id", "name"], [])
        assert "no rows" in result.lower()
        assert "id" in result
        assert "name" in result

    def test_basic_table(self):
        result = _results_to_markdown(
            ["id", "name"],
            [(1, "Alice"), (2, "Bob")],
        )
        assert "| id | name |" in result
        assert "| 1 | Alice |" in result
        assert "| 2 | Bob |" in result
        assert "Total: 2 rows" in result

    def test_none_values(self):
        result = _results_to_markdown(["col"], [(None,)])
        assert "NULL" in result

    def test_pipe_escape(self):
        result = _results_to_markdown(["val"], [("a|b",)])
        assert "a\\|b" in result

    def test_truncate_long_cell(self):
        long_val = "x" * 200
        result = _results_to_markdown(["val"], [(long_val,)])
        assert "..." in result
        assert len(long_val) > 100  # original is long

    def test_truncate_rows(self):
        rows = [(i,) for i in range(150)]
        result = _results_to_markdown(["num"], rows)
        assert "Showing 100 of 150" in result

    def test_separator_row(self):
        result = _results_to_markdown(["a", "b"], [(1, 2)])
        lines = result.strip().split("\n")
        assert "---" in lines[1]


# ===========================================================================
# _execute_postgres_query
# ===========================================================================


class TestExecutePostgresQuery:
    @pytest.mark.asyncio
    async def test_success(self):
        from app.utils.execute_query import _execute_postgres_query

        mock_client = MagicMock()
        mock_client.resize_pool = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.execute_query_raw = AsyncMock(return_value=(["id", "name"], [(1, "Alice")]))
        mock_client.close = AsyncMock()
        mock_client.get_connection_info.return_value = {
            "host": "localhost", "port": 5432, "database": "test", "user": "admin"
        }

        mock_builder = MagicMock()
        mock_builder.get_client.return_value = mock_client

        with patch(
            "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
            new_callable=AsyncMock,
            return_value=mock_builder,
        ):
            result = await _execute_postgres_query("SELECT 1", MagicMock(), "conn-1")

        assert result["ok"] is True
        assert result["columns"] == ["id", "name"]
        assert result["rows"] == [(1, "Alice")]
        mock_client.resize_pool.assert_called_once_with(min_pool_size=1, max_pool_size=1)
        mock_client.connect.assert_awaited_once()
        mock_client.execute_query_raw.assert_awaited_once_with("SELECT 1", timeout_s=120, max_rows=1001)
        mock_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_multi_statement_executes_only_last_statement(self):
        from app.utils.execute_query import _execute_postgres_query

        mock_client = MagicMock()
        mock_client.resize_pool = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.execute_query_raw = AsyncMock(return_value=(["id"], [(2,)]))
        mock_client.close = AsyncMock()
        mock_client.get_connection_info.return_value = {
            "host": "localhost", "port": 5432, "database": "test", "user": "admin"
        }

        mock_builder = MagicMock()
        mock_builder.get_client.return_value = mock_client

        with patch(
            "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
            new_callable=AsyncMock,
            return_value=mock_builder,
        ):
            result = await _execute_postgres_query(
                "SELECT 1; SELECT 2 AS id", MagicMock(), "conn-1"
            )

        assert result["ok"] is True
        assert result["columns"] == ["id"]
        assert result["rows"] == [(2,)]
        mock_client.execute_query_raw.assert_awaited_once_with("SELECT 2 AS id", timeout_s=120, max_rows=1001)

    @pytest.mark.asyncio
    async def test_empty_rows(self):
        from app.utils.execute_query import _execute_postgres_query

        mock_client = MagicMock()
        mock_client.resize_pool = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.execute_query_raw = AsyncMock(return_value=(["id"], []))
        mock_client.close = AsyncMock()
        mock_client.get_connection_info.return_value = {
            "host": "localhost", "port": 5432, "database": "test", "user": "admin"
        }

        mock_builder = MagicMock()
        mock_builder.get_client.return_value = mock_client

        with patch(
            "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
            new_callable=AsyncMock,
            return_value=mock_builder,
        ):
            result = await _execute_postgres_query("SELECT 1 WHERE FALSE", MagicMock())

        assert result["ok"] is True
        assert result["rows"] == []
        mock_client.resize_pool.assert_called_once_with(min_pool_size=1, max_pool_size=1)
        mock_client.connect.assert_awaited_once()
        mock_client.execute_query_raw.assert_awaited_once_with("SELECT 1 WHERE FALSE", timeout_s=120, max_rows=1001)
        mock_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failure(self):
        from app.utils.execute_query import _execute_postgres_query

        with patch(
            "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
            new_callable=AsyncMock,
            side_effect=ConnectionError("connection refused"),
        ):
            result = await _execute_postgres_query("SELECT 1", MagicMock())

        assert result["ok"] is False
        assert "connection refused" in result["error"]


# ===========================================================================
# _execute_snowflake_query
# ===========================================================================


class TestExecuteSnowflakeQuery:
    CONFIG = {"auth": {"accountIdentifier": "acc-1", "warehouse": "WH_1", "patToken": "pat-123"}}

    @staticmethod
    def _patches(config, run=None) -> tuple:
        from app.sources.external.snowflake.statements import (
            SnowflakeColumn,
            SnowflakeResult,
        )

        runner = MagicMock()
        runner.run = run or AsyncMock(return_value=SnowflakeResult(
            columns=[SnowflakeColumn("N", "fixed", 0)], rows=[[42]],
        ))
        data_source = MagicMock()
        data_source.http.close = AsyncMock()
        return runner, data_source, (
            patch(
                "app.sources.client.snowflake.snowflake.SnowflakeClient._get_connector_config",
                new_callable=AsyncMock, return_value=config,
            ),
            patch("app.sources.external.snowflake.warehouse.SnowflakeDataSource", return_value=data_source),
            patch("app.sources.external.snowflake.warehouse.SnowflakeStatementRunner", return_value=runner),
        )

    @pytest.mark.asyncio
    async def test_runs_through_the_sql_api_with_a_timeout_and_closes_the_client(self) -> None:
        from app.utils.execute_query import _execute_snowflake_query

        runner, data_source, patches = self._patches(self.CONFIG)
        with patches[0], patches[1], patches[2] as runner_cls:
            result = await _execute_snowflake_query("SELECT 1", MagicMock(), "conn-sf")

        assert result == {"ok": True, "columns": ["N"], "rows": [[42]]}
        runner.run.assert_awaited_once_with("SELECT 1", timeout_s=SQL_QUERY_TIMEOUT_S, max_rows=SQL_MAX_ROWS + 1)
        kwargs = runner_cls.call_args.kwargs
        assert kwargs["warehouse"] == "WH_1"
        assert kwargs["session_parameters"] == {"QUERY_TAG": "pipeshub:agent"}
        assert kwargs["slots"] is not None
        data_source.http.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_warehouse_fails_before_any_call(self) -> None:
        from app.utils.execute_query import _execute_snowflake_query

        config = {"auth": {"accountIdentifier": "acc-1", "patToken": "pat-123"}}
        runner, _, patches = self._patches(config)
        with patches[0], patches[1], patches[2]:
            result = await _execute_snowflake_query("SELECT 1", MagicMock())

        assert result["ok"] is False
        assert "warehouse" in result["error"]
        runner.run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_token_is_reported(self) -> None:
        from app.utils.execute_query import _execute_snowflake_query

        config = {"auth": {"accountIdentifier": "acc-1", "warehouse": "WH"}}
        _, _, patches = self._patches(config)
        with patches[0], patches[1], patches[2]:
            result = await _execute_snowflake_query("SELECT 1", MagicMock())

        assert result["ok"] is False
        assert "personal access token" in result["error"]

    @pytest.mark.asyncio
    async def test_a_refused_statement_is_reported_and_the_client_closed(self) -> None:
        from app.sources.external.snowflake.statements import SnowflakeFetchError
        from app.utils.execute_query import _execute_snowflake_query

        run = AsyncMock(side_effect=SnowflakeFetchError("Object 'X' does not exist", sqlstate="42S02"))
        _, data_source, patches = self._patches(self.CONFIG, run=run)
        with patches[0], patches[1], patches[2]:
            result = await _execute_snowflake_query("SELECT * FROM X", MagicMock())

        assert result["ok"] is False
        assert "does not exist" in result["error"]
        data_source.http.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_config_is_reported(self) -> None:
        from app.utils.execute_query import _execute_snowflake_query

        with patch(
            "app.sources.client.snowflake.snowflake.SnowflakeClient._get_connector_config",
            new_callable=AsyncMock, side_effect=ValueError("Failed to get Snowflake connector configuration"),
        ):
            result = await _execute_snowflake_query("SELECT 1", MagicMock())

        assert result["ok"] is False
        assert "configuration" in result["error"]


# ===========================================================================


class TestExecuteMariadbQuery:
    @pytest.mark.asyncio
    async def test_success(self):
        from app.utils.execute_query import _execute_mariadb_query

        mock_client = MagicMock()
        mock_client.execute_read_only_query = AsyncMock(return_value=(["col"], [(1,)], False))
        mock_client.get_connection_info.return_value = {
            "host": "localhost", "port": 3306, "database": "mydb", "user": "root"
        }
        mock_client.close = AsyncMock()

        mock_builder = MagicMock()
        mock_builder.get_client.return_value = mock_client

        with patch(
            "app.sources.client.mariadb.mariadb.MariaDBClientBuilder.build_from_services",
            new_callable=AsyncMock,
            return_value=mock_builder,
        ):
            result = await _execute_mariadb_query("SELECT 1", MagicMock(), "conn-m")

        assert result["ok"] is True
        assert result["columns"] == ["col"]
        assert result["rows"] == [(1,)]
        mock_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_certificate_file_is_gone_after_a_query_that_fails(self, tmp_path, monkeypatch) -> None:
        """The private authority of a connector is written to a file for the driver; only close() removes it."""
        import tempfile

        from app.sources.client.mariadb.mariadb import MariaDBClient
        from app.utils.execute_query import _execute_mariadb_query

        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        client = MariaDBClient(host="127.0.0.1", port=1, user="u", password="p", database="d", timeout=1, ssl_ca_pem="PEM")
        builder = MagicMock()
        builder.get_client.return_value = client
        seen = []
        kwargs = client._connect_kwargs

        async def written() -> dict:
            made = await kwargs()
            seen.extend(p.name for p in tmp_path.glob("mariadb-ca-*.pem"))
            return made

        monkeypatch.setattr(client, "_connect_kwargs", written)
        with patch(
            "app.sources.client.mariadb.mariadb.MariaDBClientBuilder.build_from_services",
            new_callable=AsyncMock,
            return_value=builder,
        ):
            result = await _execute_mariadb_query("SELECT 1", MagicMock(), "conn-m")
        assert result["ok"] is False
        assert seen and not list(tmp_path.glob("mariadb-ca-*"))

    @pytest.mark.asyncio
    async def test_failure(self):
        from app.utils.execute_query import _execute_mariadb_query

        with patch(
            "app.sources.client.mariadb.mariadb.MariaDBClientBuilder.build_from_services",
            new_callable=AsyncMock,
            side_effect=ConnectionError("refused"),
        ):
            result = await _execute_mariadb_query("SELECT 1", MagicMock())

        assert result["ok"] is False
        assert "refused" in result["error"]


# ===========================================================================
# _execute_query_impl
# ===========================================================================


class TestExecuteQueryImpl:
    @pytest.mark.asyncio
    async def test_unsafe_query_rejected(self):
        from app.utils.execute_query import _execute_query_impl

        result = await _execute_query_impl(
            "DROP TABLE users", "PostgreSQL", MagicMock()
        )
        assert result["ok"] is False
        assert "Blocked" in result["error"]

    @pytest.mark.asyncio
    async def test_unknown_source(self):
        from app.utils.execute_query import _execute_query_impl

        result = await _execute_query_impl(
            "SELECT 1", "OracleDB", MagicMock()
        )
        assert result["ok"] is False
        assert "Unknown data source" in result["error"]

    @pytest.mark.asyncio
    async def test_postgres_dispatch(self):
        from app.utils.execute_query import _execute_query_impl

        with patch(
            "app.utils.execute_query._execute_postgres_query",
            new_callable=AsyncMock,
            return_value={"ok": True, "columns": ["id"], "rows": [(1,)]},
        ) as mock_pg:
            result = await _execute_query_impl(
                "SELECT 1", "PostgreSQL", MagicMock(), "conn-1"
            )

        mock_pg.assert_awaited_once()
        assert result["ok"] is True
        assert "markdown_result" in result
        assert result["row_count"] == 1

    @pytest.mark.asyncio
    async def test_snowflake_dispatch(self):
        from app.utils.execute_query import _execute_query_impl

        with patch(
            "app.utils.execute_query._execute_snowflake_query",
            new_callable=AsyncMock,
            return_value={"ok": True, "columns": ["x"], "rows": [(1,)]},
        ) as mock_sf:
            result = await _execute_query_impl(
                "SELECT 1", "Snowflake", MagicMock(), "conn-sf"
            )

        mock_sf.assert_awaited_once()
        assert result["ok"] is True

    @pytest.mark.asyncio
    async def test_mariadb_dispatch(self):
        from app.utils.execute_query import _execute_query_impl

        with patch(
            "app.utils.execute_query._execute_mariadb_query",
            new_callable=AsyncMock,
            return_value={"ok": True, "columns": ["v"], "rows": [(99,)]},
        ) as mock_maria:
            result = await _execute_query_impl(
                "SELECT 1", "MariaDB", MagicMock(), "conn-m"
            )

        mock_maria.assert_awaited_once()
        assert result["ok"] is True

    @pytest.mark.asyncio
    async def test_result_contains_raw_columns_and_rows(self):
        from app.utils.execute_query import _execute_query_impl

        with patch(
            "app.utils.execute_query._execute_postgres_query",
            new_callable=AsyncMock,
            return_value={"ok": True, "columns": ["a", "b"], "rows": [(1, 2)]},
        ):
            result = await _execute_query_impl(
                "SELECT a, b FROM t", "PostgreSQL", MagicMock(), "conn-1"
            )

        assert result["raw_columns"] == ["a", "b"]
        assert result["raw_rows"] == [(1, 2)]

    @pytest.mark.asyncio
    async def test_error_forwarded(self):
        from app.utils.execute_query import _execute_query_impl

        with patch(
            "app.utils.execute_query._execute_postgres_query",
            new_callable=AsyncMock,
            return_value={"ok": False, "error": "connection refused"},
        ):
            result = await _execute_query_impl(
                "SELECT 1", "PostgreSQL", MagicMock()
            )

        assert result["ok"] is False
        assert "connection refused" in result["error"]

    @pytest.mark.asyncio
    async def test_empty_connector_id_normalized(self):
        from app.utils.execute_query import _execute_query_impl

        with patch(
            "app.utils.execute_query._execute_postgres_query",
            new_callable=AsyncMock,
            return_value={"ok": True, "columns": [], "rows": []},
        ) as mock_pg:
            await _execute_query_impl(
                "SELECT 1", "PostgreSQL", MagicMock(), "  "
            )

        call_kwargs = mock_pg.call_args
        assert call_kwargs[1].get("connector_instance_id") is None or \
            call_kwargs.kwargs.get("connector_instance_id") is None


# ===========================================================================
# create_execute_query_tool
# ===========================================================================


def _reachable(
    reachable: bool = True, app_org: str = "org-1", allowed: tuple[str, ...] = ("conn-1",),
) -> dict:
    """Factory kwargs for a user in org-1 whose graph admits the connector when
    ``reachable``, on a tool allowed to query ``allowed``."""
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": "conn-1", "orgId": app_org})
    graph.get_user_by_user_id = AsyncMock(return_value={"id": "user-key"})
    graph.check_access = AsyncMock(
        side_effect=lambda user_key, org_id, node_ids=(), **_: AccessCheck(
            node_ids=frozenset(node_ids) if reachable else frozenset(),
        ),
    )
    return {
        "graph_provider": graph, "org_id": "org-1", "user_id": "u1",
        "allowed_connector_ids": frozenset(allowed),
    }


class TestSqlToolConnectorAccess:
    """The model picks the connector and the query runs with its credentials, so
    the user must reach that connector, in the caller's org."""

    async def _call(self, connector_id="conn-1", **factory) -> tuple[dict, AsyncMock]:
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            return_value={"ok": True, "markdown_result": "| x |"},
        ) as impl:
            tool = create_execute_query_tool(config_service=MagicMock(), **factory)
            result = await tool.ainvoke({
                "query": "SELECT 1", "source_name": "PostgreSQL", "connector_id": connector_id,
            })
        return result, impl

    @pytest.mark.asyncio
    async def test_a_reachable_connector_runs_the_query(self) -> None:
        factory = _reachable()
        result, impl = await self._call(**factory)
        assert result["ok"] is True
        assert impl.await_args.kwargs["connector_instance_id"] == "conn-1"
        call = factory["graph_provider"].check_access.await_args
        assert call.args == ("user-key", "org-1") and list(call.kwargs["node_ids"]) == ["conn-1"]

    @pytest.mark.asyncio
    async def test_an_unreachable_connector_is_refused(self) -> None:
        result, impl = await self._call(**_reachable(reachable=False))
        assert result["ok"] is False and "not available" in result["error"]
        impl.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failed_access_check_keeps_the_graph_error_out_of_the_tool_result(self) -> None:
        """The tool result goes to the model; the graph's text (host, query, values) must not."""
        secret = "neo4j://graph-db.internal.example:7687 MATCH (u:User {id: 'gk-7f3a9c'})"
        factory = _reachable()
        factory["graph_provider"].get_user_by_user_id = AsyncMock(side_effect=ConnectionError(secret))
        result, impl = await self._call(**factory)
        assert result["ok"] is False and "Query execution failed" in result["error"]
        assert secret not in result["error"] and "graph-db.internal" not in result["error"]
        impl.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_connector_of_another_org_is_refused(self) -> None:
        factory = _reachable(app_org="org-2")
        result, impl = await self._call(**factory)
        assert result["ok"] is False
        impl.assert_not_called()
        factory["graph_provider"].check_access.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_connector_id_no_longer_falls_back_to_a_default(self) -> None:
        result, impl = await self._call(connector_id="  ", **_reachable())
        assert result["ok"] is False and "connector_id is required" in result["error"]
        impl.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_user_is_refused(self) -> None:
        factory = _reachable()
        factory.pop("user_id")
        result, impl = await self._call(**factory)
        assert result["ok"] is False
        impl.assert_not_called()


class TestCreateExecuteQueryTool:
    def test_creates_tool(self):
        from app.utils.execute_query import create_execute_query_tool

        tool = create_execute_query_tool(config_service=MagicMock(), allowed_connector_ids={"conn-1"})
        assert tool.name == "execute_sql_query"

    @pytest.mark.asyncio
    async def test_tool_invocation_success(self):
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            return_value={
                "ok": True,
                "markdown_result": "| x |\n|---|\n| 1 |",
                "row_count": 1,
                "column_count": 1,
                "raw_columns": ["x"],
                "raw_rows": [(1,)],
            },
        ):
            tool = create_execute_query_tool(config_service=MagicMock(), **_reachable())
            result = await tool.ainvoke({
                "query": "SELECT 1",
                "source_name": "PostgreSQL",
                "connector_id": "conn-1",
                "reason": "test",
            })

        assert result["ok"] is True
        assert "raw_columns" not in result
        assert "raw_rows" not in result

    @pytest.mark.asyncio
    async def test_tool_invocation_error(self):
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            return_value={"ok": False, "error": "blocked"},
        ):
            tool = create_execute_query_tool(config_service=MagicMock(), **_reachable())
            result = await tool.ainvoke({
                "query": "DROP TABLE x",
                "source_name": "PostgreSQL",
                "connector_id": "conn-1",
            })

        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_tool_invocation_exception(self):
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            side_effect=RuntimeError("unexpected"),
        ):
            tool = create_execute_query_tool(config_service=MagicMock(), **_reachable())
            result = await tool.ainvoke({
                "query": "SELECT 1",
                "source_name": "PostgreSQL",
                "connector_id": "conn-1",
            })

        assert result["ok"] is False
        assert "unexpected" in result["error"]

class TestTheFullResultRows:
    """The tool hands a query's full result rows to the edition's hook (``SqlExtension``). These run with the
    default one, whichever this build installs: a CSV of the rows is exported in the background."""

    @pytest.fixture(autouse=True)
    def _default_sql_extension(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.agents.sql_extension import default_sql_extension

        monkeypatch.setattr("app.edition_services.sql_extension", default_sql_extension)

    @pytest.mark.asyncio
    async def test_csv_export_registered_when_prerequisites_met(self):
        from app.utils.execute_query import create_execute_query_tool

        mock_blob_store = AsyncMock()
        mock_blob_store.save_conversation_file_to_storage = AsyncMock(
            return_value={"url": "https://example.com/file.csv"}
        )

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            return_value={
                "ok": True,
                "markdown_result": "| x |\n|---|\n| 1 |",
                "row_count": 1,
                "column_count": 1,
                "raw_columns": ["x"],
                "raw_rows": [(1,)],
            },
        ), patch(
            "app.utils.execute_query.register_task",
        ) as mock_register:
            tool = create_execute_query_tool(
                config_service=MagicMock(),
                conversation_id="conv-1",
                blob_store=mock_blob_store,
                **_reachable(),
            )
            result = await tool.ainvoke({
                "query": "SELECT 1",
                "source_name": "PostgreSQL",
                "connector_id": "conn-1",
            })

        assert result["ok"] is True
        mock_register.assert_called_once()
        assert mock_register.call_args[0][0] == "conv-1"

    @pytest.mark.asyncio
    async def test_csv_export_is_an_artifact_owned_by_the_user(self):
        # Local storage has no signed URL; the owned record is the only way
        # the user can download the export (through the record stream).
        from app.utils.execute_query import create_execute_query_tool

        mock_blob_store = AsyncMock()
        mock_blob_store.save_versioned_artifact_to_storage = AsyncMock(
            return_value={"documentId": "doc-1", "fileName": "q.csv"}
        )
        graph = MagicMock()

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            return_value={
                "ok": True,
                "markdown_result": "| x |",
                "row_count": 2,
                "column_count": 1,
                "raw_columns": ["x"],
                "raw_rows": [(1,), (2,)],
            },
        ), patch(
            "app.utils.execute_query.register_task",
        ) as mock_register, patch(
            "app.sandbox.artifact_upload.create_artifact_record",
            AsyncMock(return_value="rec-1"),
        ) as create, patch(
            "app.utils.execute_query._connector_is_accessible",
            AsyncMock(return_value=True),
        ), patch(
            "app.utils.execute_query._connector_is_public_only",
            AsyncMock(return_value=False),
        ):
            tool = create_execute_query_tool(
                config_service=MagicMock(),
                graph_provider=graph,
                org_id="org-1",
                conversation_id="conv-1",
                blob_store=mock_blob_store,
                user_id="user-1",
                allowed_connector_ids={"conn-1"},
            )
            await tool.ainvoke({
                "query": "SELECT x",
                "source_name": "PostgreSQL",
                "connector_id": "conn-1",
            })
            result = await mock_register.call_args[0][1]

        (entry,) = result["artifacts"]
        assert result["type"] == "artifacts"
        assert (entry["recordId"], entry["mimeType"]) == ("rec-1", "text/csv")
        kwargs = create.await_args.kwargs
        assert (kwargs["graph_provider"], kwargs["user_id"], kwargs["document_id"]) == (graph, "user-1", "doc-1")
        assert kwargs["source_tool"] == "sql.execute_sql_query"
        csv_lines = mock_blob_store.save_versioned_artifact_to_storage.await_args.kwargs["file_bytes"].decode().splitlines()
        assert csv_lines == ["x", "1", "2"]

    @pytest.mark.asyncio
    async def test_csv_export_goes_to_the_artifact_owner_and_access_is_the_run_users(self) -> None:
        """A service-account agent queries with its creator's access; the CSV it
        makes belongs to the person chatting."""
        from app.utils.execute_query import create_execute_query_tool

        mock_blob_store = AsyncMock()
        mock_blob_store.save_versioned_artifact_to_storage = AsyncMock(
            return_value={"documentId": "doc-1", "fileName": "q.csv"}
        )
        graph = MagicMock()

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            return_value={
                "ok": True, "markdown_result": "| x |", "row_count": 1, "column_count": 1,
                "raw_columns": ["x"], "raw_rows": [(1,)],
            },
        ), patch(
            "app.utils.execute_query.register_task",
        ) as mock_register, patch(
            "app.sandbox.artifact_upload.create_artifact_record",
            AsyncMock(return_value="rec-1"),
        ) as create, patch(
            "app.utils.execute_query._connector_is_accessible",
            AsyncMock(return_value=True),
        ) as accessible, patch(
            "app.utils.execute_query._connector_is_public_only",
            AsyncMock(return_value=False),
        ):
            tool = create_execute_query_tool(
                config_service=MagicMock(),
                graph_provider=graph,
                org_id="org-1",
                conversation_id="conv-1",
                blob_store=mock_blob_store,
                user_id="u-alice",
                allowed_connector_ids={"conn-1"},
                artifact_owner_user_id="u-bob",
            )
            await tool.ainvoke({"query": "SELECT x", "source_name": "PostgreSQL", "connector_id": "conn-1"})
            await mock_register.call_args[0][1]

        assert accessible.await_args.args[2] == "u-alice"
        assert create.await_args.kwargs["user_id"] == "u-bob"

    @pytest.mark.asyncio
    async def test_csv_export_not_registered_without_conversation_id(self):
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            return_value={
                "ok": True,
                "markdown_result": "| x |",
                "row_count": 1,
                "column_count": 1,
                "raw_columns": ["x"],
                "raw_rows": [(1,)],
            },
        ), patch(
            "app.utils.execute_query.register_task",
        ) as mock_register:
            tool = create_execute_query_tool(
                config_service=MagicMock(),
                conversation_id=None,
                **_reachable(),
            )
            await tool.ainvoke({
                "query": "SELECT 1",
                "source_name": "PostgreSQL",
                "connector_id": "conn-1",
            })

        mock_register.assert_not_called()

    @pytest.mark.asyncio
    async def test_csv_export_is_stamped_with_the_turn_run_id(self) -> None:
        from app.utils.execute_query import create_execute_query_tool

        impl = {"ok": True, "markdown_result": "|x|", "row_count": 1, "column_count": 1,
                "raw_columns": ["x"], "raw_rows": [(1,)]}
        with patch("app.utils.execute_query._execute_query_impl", new_callable=AsyncMock, return_value=impl), \
                patch("app.utils.execute_query.register_task") as register, \
                patch("app.sandbox.artifact_upload.save_query_result_csv", new_callable=AsyncMock) as save:
            tool = create_execute_query_tool(
                config_service=MagicMock(), conversation_id="conv-1", blob_store=MagicMock(),
                run_id="run-9", **_reachable(),
            )
            result = await tool.ainvoke({"query": "SELECT 1", "source_name": "PostgreSQL", "connector_id": "conn-1"})
            await register.call_args[0][1]

        assert save.await_args.kwargs["run_id"] == "run-9"
        assert "result_artifact" not in result

    @pytest.mark.asyncio
    async def test_the_rows_and_the_turn_go_to_the_editions_hook(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.agents.sql_extension import SqlExtension
        from app.utils.execute_query import create_execute_query_tool

        kept: list[dict] = []

        class _Recording(SqlExtension):
            async def keep_query_result(self, result: dict, **kwargs: object) -> None:
                kept.append(kwargs)
                result["kept"] = True

        monkeypatch.setattr("app.edition_services.sql_extension", lambda: _Recording())
        impl = {"ok": True, "markdown_result": "|x|", "row_count": 1, "column_count": 1,
                "raw_columns": ["x"], "raw_rows": [(1,)]}
        with patch("app.utils.execute_query._execute_query_impl", new_callable=AsyncMock, return_value=impl):
            tool = create_execute_query_tool(
                config_service=MagicMock(), conversation_id="conv-1", run_id="run-9",
                artifact_owner_user_id="u-bob", **_reachable(),
            )
            result = await tool.ainvoke({"query": "SELECT 1", "source_name": "PostgreSQL", "connector_id": "conn-1"})

        (call,) = kept
        assert (call["columns"], call["rows"], call["run_id"]) == (["x"], [(1,)], "run-9")
        assert (call["user_id"], call["artifact_owner_user_id"], call["source_name"]) == ("u1", "u-bob", "PostgreSQL")
        assert result["kept"] is True
        assert "raw_columns" not in result and "raw_rows" not in result


class TestExecuteQueryToolConnectorAllowlist:
    """The query runs with the connector's stored credentials, so the tool must
    refuse any connector_id outside the allowlist without building a client."""

    @staticmethod
    def _ok_result():
        return {"ok": True, "markdown_result": "| x |", "row_count": 1, "column_count": 1}

    @pytest.mark.asyncio
    async def test_unlisted_connector_id_is_rejected_without_running_query(self):
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl", new_callable=AsyncMock,
        ) as mock_impl:
            tool = create_execute_query_tool(
                config_service=MagicMock(), allowed_connector_ids={"agent-pg"},
            )
            result = await tool.ainvoke({
                "query": "SELECT * FROM salaries",
                "source_name": "PostgreSQL",
                "connector_id": "other-teams-pg",
            })

        assert result["ok"] is False
        assert "other-teams-pg" in result["error"]
        assert "agent-pg" not in result["error"]
        mock_impl.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_connector_id_is_rejected_without_running_query(self):
        """An empty ID would otherwise fall through to default config
        resolution, which picks a connector the agent never named."""
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl", new_callable=AsyncMock,
        ) as mock_impl:
            tool = create_execute_query_tool(
                config_service=MagicMock(), allowed_connector_ids={"agent-pg"},
            )
            for connector_id in ("", "   "):
                result = await tool.ainvoke({
                    "query": "SELECT 1",
                    "source_name": "PostgreSQL",
                    "connector_id": connector_id,
                })
                assert result["ok"] is False

        mock_impl.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_allowlist_rejects_everything(self):
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl", new_callable=AsyncMock,
        ) as mock_impl:
            tool = create_execute_query_tool(config_service=MagicMock(), allowed_connector_ids=())
            result = await tool.ainvoke({
                "query": "SELECT 1",
                "source_name": "PostgreSQL",
                "connector_id": "any-pg",
            })

        assert result["ok"] is False
        mock_impl.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_listed_connector_id_runs_against_that_connector(self):
        from app.utils.execute_query import create_execute_query_tool

        with patch(
            "app.utils.execute_query._execute_query_impl",
            new_callable=AsyncMock,
            return_value=self._ok_result(),
        ) as mock_impl:
            tool = create_execute_query_tool(
                config_service=MagicMock(), **_reachable(allowed=("agent-pg", "agent-sf")),
            )
            result = await tool.ainvoke({
                "query": "SELECT 1",
                "source_name": "PostgreSQL",
                "connector_id": "  agent-pg  ",
            })

        assert result["ok"] is True
        assert mock_impl.await_args.kwargs["connector_instance_id"] == "agent-pg"

    def test_allowlist_is_required(self):
        from app.utils.execute_query import create_execute_query_tool

        with pytest.raises(TypeError):
            create_execute_query_tool(config_service=MagicMock())


class TestSqlConnectorInstanceIds:
    def test_returns_configured_sql_instances_in_org(self):
        instances = [
            {"_key": "pg-1", "type": "POSTGRESQL", "isConfigured": True, "orgId": "org-1"},
            {"_key": "sf-1", "type": "snowflake", "isConfigured": True},
            {"id": "maria-1", "type": "MARIADB", "isConfigured": True, "orgId": "org-1"},
        ]
        assert sql_connector_instance_ids(instances, "org-1") == {"pg-1", "sf-1", "maria-1"}

    def test_excludes_other_orgs_unconfigured_and_non_sql(self):
        instances = [
            {"_key": "pg-other-org", "type": "POSTGRESQL", "isConfigured": True, "orgId": "org-2"},
            {"_key": "pg-unconfigured", "type": "POSTGRESQL", "isConfigured": False},
            {"_key": "slack-1", "type": "SLACK", "isConfigured": True},
            {"type": "POSTGRESQL", "isConfigured": True},
            "not-a-dict",
        ]
        assert sql_connector_instance_ids(instances, "org-1") == frozenset()

    def test_none(self):
        assert sql_connector_instance_ids(None, "org-1") == frozenset()


class TestAgentKnowledgeSqlConnectorIds:
    def test_returns_only_sql_connector_ids(self):
        knowledge = [
            {"connectorId": "pg-1", "type": "POSTGRESQL"},
            {"connectorId": " sf-1 ", "type": "Snowflake"},
            {"connectorId": "drive-1", "type": "GOOGLE_DRIVE"},
            {"connectorId": "kb-1", "type": "KB"},
            {"type": "MARIADB"},
            {"connectorId": "  ", "type": "MARIADB"},
            None,
        ]
        assert agent_knowledge_sql_connector_ids(knowledge) == {"pg-1", "sf-1"}

    def test_none(self):
        assert agent_knowledge_sql_connector_ids(None) == frozenset()


# ===========================================================================
# has_sql_connector_configured
# ===========================================================================


class TestHasSqlConnectorConfigured:
    @pytest.mark.asyncio
    async def test_returns_true_when_configured_sql_connector_exists(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            return_value=[
                {"type": "POSTGRESQL", "isConfigured": True},
                {"type": "GOOGLE_DRIVE", "isConfigured": True},
            ]
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is True

    @pytest.mark.asyncio
    async def test_returns_true_for_snowflake(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            return_value=[{"type": "SNOWFLAKE", "isConfigured": True}]
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is True

    @pytest.mark.asyncio
    async def test_returns_true_for_mariadb(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            return_value=[{"type": "MARIADB", "isConfigured": True}]
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is True

    @pytest.mark.asyncio
    async def test_type_matching_is_case_insensitive(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            return_value=[{"type": "postgresql", "isConfigured": True}]
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is True

    @pytest.mark.asyncio
    async def test_returns_false_when_sql_connector_not_configured(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            return_value=[{"type": "POSTGRESQL", "isConfigured": False}]
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is False

    @pytest.mark.asyncio
    async def test_returns_false_when_no_sql_connector_present(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            return_value=[{"type": "SLACK", "isConfigured": True}]
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is False

    @pytest.mark.asyncio
    async def test_returns_false_on_empty_list(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(return_value=[])
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is False

    @pytest.mark.asyncio
    async def test_returns_false_on_none(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(return_value=None)
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is False

    @pytest.mark.asyncio
    async def test_swallows_exception_and_returns_false(self):
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            side_effect=RuntimeError("db down")
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is False

    @pytest.mark.asyncio
    async def test_forwards_user_and_org_to_graph_provider(self):
        from app.config.constants.arangodb import CollectionNames
        from app.connectors.core.registry.connector_builder import ConnectorScope

        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(return_value=[])
        await has_sql_connector_configured(graph_provider, "user-42", "org-7")

        graph_provider.get_user_connector_instances.assert_awaited_once_with(
            collection=CollectionNames.APPS.value,
            user_id="user-42",
            org_id="org-7",
            team_scope=ConnectorScope.TEAM.value,
            personal_scope=ConnectorScope.PERSONAL.value,
        )

    @pytest.mark.asyncio
    async def test_missing_is_configured_field_is_treated_as_not_configured(self):
        """A SQL type with no isConfigured field should not count (default falsy)."""
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            return_value=[{"type": "POSTGRESQL"}]
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is False

    @pytest.mark.asyncio
    async def test_is_configured_uses_truthy_check(self):
        """isConfigured uses truthy semantics for consistency with the rest of the codebase
        (e.g. connector_registry.py uses .get('isConfigured', False) in a truthy context).
        Truthy non-bool values (e.g. a string 'true' from a JSON path) should count."""
        graph_provider = MagicMock()
        graph_provider.get_user_connector_instances = AsyncMock(
            return_value=[{"type": "SNOWFLAKE", "isConfigured": "true"}]
        )
        assert await has_sql_connector_configured(graph_provider, "u1", "o1") is True

    @pytest.mark.asyncio
    async def test_falsy_is_configured_values_are_not_configured(self):
        """Empty string, 0, None, and False should all be treated as not configured."""
        for falsy in ("", 0, None, False):
            graph_provider = MagicMock()
            graph_provider.get_user_connector_instances = AsyncMock(
                return_value=[{"type": "POSTGRESQL", "isConfigured": falsy}]
            )
            assert (
                await has_sql_connector_configured(graph_provider, "u1", "o1") is False
            ), f"expected False for isConfigured={falsy!r}"


# ===========================================================================
# agent_knowledge_has_sql_connector
# ===========================================================================


class TestAgentKnowledgeHasSqlConnector:
    def test_none(self):
        assert agent_knowledge_has_sql_connector(None) is False

    def test_empty_list(self):
        assert agent_knowledge_has_sql_connector([]) is False

    def test_postgresql_type(self):
        assert agent_knowledge_has_sql_connector([{"type": "POSTGRESQL"}]) is True

    def test_snowflake_type(self):
        assert agent_knowledge_has_sql_connector([{"type": "SNOWFLAKE"}]) is True

    def test_mariadb_type(self):
        assert agent_knowledge_has_sql_connector([{"type": "MARIADB"}]) is True

    def test_case_insensitive(self):
        assert agent_knowledge_has_sql_connector([{"type": "postgresql"}]) is True
        assert agent_knowledge_has_sql_connector([{"type": "Snowflake"}]) is True

    def test_non_sql_connector(self):
        assert agent_knowledge_has_sql_connector(
            [{"type": "GOOGLE_DRIVE"}, {"type": "SLACK"}]
        ) is False

    def test_mixed_list_returns_true_when_any_sql(self):
        assert agent_knowledge_has_sql_connector(
            [{"type": "GOOGLE_DRIVE"}, {"type": "POSTGRESQL"}]
        ) is True

    def test_non_dict_items_ignored(self):
        assert agent_knowledge_has_sql_connector(
            ["POSTGRESQL", None, 42, {"type": "POSTGRESQL"}]
        ) is True

    def test_dict_without_type_key(self):
        assert agent_knowledge_has_sql_connector([{"name": "x"}]) is False


@pytest.mark.parametrize("sql", [
    "SELECT LOAD_FILE('/etc/hostname')",
    "SELECT pg_terminate_backend(1)",
    "SELECT set_config('search_path', 'x', false)",
    "SELECT pg_sleep /* x */ (60)",
    "SELECT SLEEP(60)",
    "SELECT nextval('s')",
    "SELECT 1 /* a /* b */ ' */ , pg_sleep(1) AS x -- '",
    "SELECT 1 -- note\r, pg_sleep(1) AS x",
    "SELECT 'a\\' , ' , SLEEP(1) -- '",
    "SELECT 1 # note\r, pg_sleep(1) AS x",
    "SELECT " + "1, " * 4000 + "pg_sleep(1)",
    "SELECT pg_terminate_backend--x\n(1)",
    "SELECT SLEEP#x\n(1)",
    "SELECT SLEEP/* x */(1)",
    "SELECT U&\"pg_s\\006Ceep\"(1)",
    "SELECT query_to_xml('select pg_terminate_backend(1)', true, true, '')",
    "SELECT cursor_to_xml('c', 1, true, true, '')",
    "SELECT exec_sql('DROP TABLE t')",
])
def test_functions_that_do_more_than_read_are_blocked(sql: str) -> None:
    assert _is_query_safe(sql)[0] is False


@pytest.mark.parametrize("sql", ["SET @x = 1", "USE other_db", "DECLARE x INT"])
def test_session_statements_are_not_reads(sql: str) -> None:
    assert _is_query_safe(sql)[0] is False



# ---- bounds: execute_sql_query: what the executors ask for, and what the model is told ----


def _patched_client(raw: AsyncMock) -> MagicMock:
    client = MagicMock()
    client.resize_pool = MagicMock()
    client.connect = AsyncMock()
    client.close = AsyncMock()
    client.execute_query_raw = raw
    client.get_connection_info.return_value = {"host": "h", "port": 1, "database": "d", "user": "u"}
    builder = MagicMock()
    builder.get_client.return_value = client
    return builder


@pytest.mark.asyncio
async def test_postgres_executor_asks_for_the_bounds() -> None:
    raw = AsyncMock(return_value=(["id"], [(1,)]))
    with patch(
        "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
        new_callable=AsyncMock,
        return_value=_patched_client(raw),
    ):
        await eq._execute_postgres_query("SELECT 1", MagicMock(), "c")
    assert raw.await_args.kwargs == {"timeout_s": SQL_QUERY_TIMEOUT_S, "max_rows": SQL_MAX_ROWS + 1}


@pytest.mark.asyncio
async def test_mariadb_executor_asks_for_the_bounds() -> None:
    raw = AsyncMock()
    read_only = AsyncMock(return_value=(["id"], [(1,)], False))
    builder = _patched_client(raw)
    builder.get_client.return_value.execute_read_only_query = read_only
    with patch(
        "app.sources.client.mariadb.mariadb.MariaDBClientBuilder.build_from_services",
        new_callable=AsyncMock,
        return_value=builder,
    ):
        result = await eq._execute_mariadb_query("SELECT 1", MagicMock(), "c")
    assert result["ok"] is True
    assert result["rows"] == [(1,)]
    raw.assert_not_awaited()
    assert read_only.await_args.kwargs == {"timeout_s": SQL_QUERY_TIMEOUT_S, "max_rows": SQL_MAX_ROWS + 1}


async def _run_on_mariadb(sql: str) -> tuple[dict, AsyncMock]:
    """The answer for ``sql`` on a MariaDB connector, and the client call that would run it."""
    read_only = AsyncMock(return_value=(["a"], [(1,)], False))
    with patch(
        "app.sources.client.mariadb.mariadb.MariaDBClientBuilder.build_from_services",
        new_callable=AsyncMock,
        return_value=_patched_client(read_only),
    ):
        result = await eq._execute_query_impl(sql, "MariaDB", MagicMock(), "c", connector_type="MariaDB")
    return result, read_only


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT 1.0INTO OUTFILE '/tmp/x' FROM t LIMIT 1",
    "SELECT 1e1INTO DUMPFILE '/tmp/x' FROM t LIMIT 1",
    "SELECT a FROM t WHERE a = 1.0LOCK IN SHARE MODE",
], ids=["outfile", "dumpfile", "locking-read"])
async def test_mariadb_keyword_right_after_a_number_never_reaches_the_client(sql: str) -> None:
    result, read_only = await _run_on_mariadb(sql)
    assert result["ok"] is False
    assert "Blocked" in result["error"]
    read_only.assert_not_awaited()


@pytest.mark.asyncio
async def test_snowflake_executor_asks_for_the_bounds() -> None:
    runner, _, patches = TestExecuteSnowflakeQuery._patches(TestExecuteSnowflakeQuery.CONFIG)
    with patches[0], patches[1], patches[2]:
        await eq._execute_snowflake_query("SELECT 1", MagicMock(), "c")
    assert runner.run.await_args.kwargs == {"timeout_s": SQL_QUERY_TIMEOUT_S, "max_rows": SQL_MAX_ROWS + 1}


@pytest.mark.asyncio
async def test_a_cut_result_is_reported_to_the_model() -> None:
    rows = [(i,) for i in range(SQL_MAX_ROWS + 1)]  # what a bounded fetch hands back
    with patch.object(eq, "_execute_postgres_query", AsyncMock(return_value={"ok": True, "columns": ["id"], "rows": rows})):
        out = await eq._execute_query_impl("SELECT id FROM t", "PostgreSQL", MagicMock(), "c")
    assert out["row_count"] == SQL_MAX_ROWS == len(out["raw_rows"])
    assert out["rows_cut_at"] == SQL_MAX_ROWS
    assert f"cut at {SQL_MAX_ROWS} rows" in out["markdown_result"]


@pytest.mark.asyncio
async def test_a_complete_result_is_not_marked_cut() -> None:
    rows = [(i,) for i in range(SQL_MAX_ROWS)]
    with patch.object(eq, "_execute_postgres_query", AsyncMock(return_value={"ok": True, "columns": ["id"], "rows": rows})):
        out = await eq._execute_query_impl("SELECT id FROM t", "PostgreSQL", MagicMock(), "c")
    assert "rows_cut_at" not in out and "cut at" not in out["markdown_result"]


@pytest.mark.asyncio
async def test_a_database_timeout_is_a_tool_error() -> None:
    raw = AsyncMock(side_effect=Exception("canceling statement due to statement timeout"))
    with patch(
        "app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services",
        new_callable=AsyncMock,
        return_value=_patched_client(raw),
    ):
        out = await eq._execute_postgres_query("SELECT pg_sleep(999)", MagicMock(), "c")
    assert out["ok"] is False and f"up to {SQL_QUERY_TIMEOUT_S}s" in out["error"]


class TestZeroRowNote:
    """A filter on a literal from the question ('America', 'stealth') returned
    nothing and the answer said "none" without checking the stored spelling."""

    @pytest.mark.parametrize(("query", "rows", "expected"), [
        ("SELECT name FROM cards WHERE keyword = 'stealth'", [], True),
        ("SELECT COUNT(*) FROM players WHERE country = 'America'", [(0,)], True),
        ("SELECT SUM(x) FROM t WHERE t.name ILIKE '%acme%'", [(None,)], True),
        ("SELECT name FROM t WHERE name = 'O''Brien'", [], True),
        ("SELECT COUNT(*) FROM players WHERE country = 'America'", [(3,)], False),
        ("SELECT name FROM cards WHERE keyword = 'stealth'", [("a",)], False),
        ("SELECT name FROM cards WHERE year = 2020", [], False),
        ("SELECT a, b FROM t WHERE c = 'x'", [(0, 0), (0, 0)], False),
        ("SELECT name FROM t WHERE name = 'a\\'b'", [], False),
        ("SELECT COUNT(*) FROM t WHERE c = 'x'", [(False,)], False),
        ("SELECT name FROM t WHERE country NOT LIKE 'America'", [], False),
        ("SELECT name FROM t WHERE country NOT ILIKE 'America'", [], False),
        ("SELECT name FROM t WHERE country NOT LIKE 'A%' AND city = 'Paris'", [], True),
        ("SELECT name FROM t WHERE id = 42 /* country = 'America' */", [], False),
        ("SELECT name FROM t WHERE id = 42 -- country = 'America'", [], False),
        ("SELECT name FROM t WHERE id = '42'", [], False),
        ("SELECT CASE WHEN kind = 'a' THEN 1 END FROM t WHERE id = 7", [], False),
        ("SELECT COUNT(*) FROM a JOIN b ON b.kind = 'gold'", [(0,)], True),
    ])
    def test_only_an_empty_result_on_a_text_literal_gets_the_note(self, query: str, rows: list, expected: bool) -> None:
        from app.utils.execute_query import _zero_row_note

        assert (_zero_row_note(query, "postgres", rows) is not None) is expected

    def test_the_note_names_the_column_and_a_case_insensitive_lookup(self) -> None:
        from app.utils.execute_query import _zero_row_note

        note = _zero_row_note("SELECT * FROM p WHERE p.country = 'America'", "mariadb", [])
        assert "p.country = 'America'" in note
        assert "LOWER(p.country) LIKE LOWER('%America%')" in note

    @pytest.mark.parametrize("query", [
        "SELECT * FROM p WHERE \"Country\" = 'America'",
        "SELECT * FROM p WHERE p.\"Country\" = 'America'",
        "SELECT * FROM p WHERE \"my \"\"odd\"\" col\" = 'America'",
    ])
    def test_a_quoted_column_is_kept_whole(self, query: str) -> None:
        from app.utils.execute_query import _zero_row_note

        column = query.split(" WHERE ")[1].split(" = ")[0]
        assert f"LOWER({column}) LIKE" in _zero_row_note(query, "postgres", [])

    def test_a_decimal_zero_counts_as_empty(self) -> None:
        from decimal import Decimal

        from app.utils.execute_query import _zero_row_note

        assert _zero_row_note("SELECT SUM(amount) FROM t WHERE region = 'West'", "postgres", [(Decimal("0"),)])

    def test_the_suggested_lookup_keeps_apostrophes_escaped(self) -> None:
        from app.utils.execute_query import _zero_row_note

        note = _zero_row_note("SELECT id FROM t WHERE name = 'O''Brien'", "postgres", [])
        assert "name = 'O'Brien'" in note
        assert "LIKE LOWER('%O''Brien%')" in note

    def test_postgres_reads_only_the_statement_it_ran(self) -> None:
        from app.utils.execute_query import _zero_row_note

        query = "SELECT name FROM t WHERE name = 'Alpha'; SELECT COUNT(*) FROM t WHERE id = -1;"
        assert _zero_row_note(query, "postgres", [(0,)]) is None

    @pytest.mark.asyncio
    async def test_the_note_reaches_the_model_with_the_empty_result(self) -> None:
        with patch.object(eq, "_execute_postgres_query", AsyncMock(return_value={"ok": True, "columns": ["n"], "rows": [(0,)]})):
            out = await eq._execute_query_impl("SELECT COUNT(*) AS n FROM p WHERE country = 'America'", "PostgreSQL", MagicMock(), "c")
        assert "the filter country = 'America' may not match the stored value" in out["markdown_result"]
        assert out["raw_rows"] == [(0,)]


async def _run_on_mariadb(sql: str) -> tuple[dict, AsyncMock]:
    """The answer for ``sql`` on a MariaDB connector, and the client builder that would connect to run it."""
    from app.utils.execute_query import _execute_query_impl

    with patch(
        "app.sources.client.mariadb.mariadb.MariaDBClientBuilder.build_from_services",
        new_callable=AsyncMock,
        side_effect=RuntimeError("would connect"),
    ) as build:
        result = await _execute_query_impl(sql, "MariaDB", MagicMock(), "c")
    return result, build


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT 1 AS a /*!50000INTO OUTFILE '/tmp/x' */",
    "SELECT 1 AS a /*M!100000INTO OUTFILE '/tmp/x' */",
    "SELECT /*! 1 */ AS a",
    "SELECT 1 # '\n /*!50000INTO OUTFILE '/tmp/x' */",
    "SELECT 1 -- '\n /*!50000INTO OUTFILE '/tmp/x' */",
    "SELECT 1 /* ' */ /*!50000INTO OUTFILE '/tmp/x' */",
    "SELECT 'a\\' /*!50000INTO OUTFILE '/tmp/x' */",
    "SELECT 1--'x' /*!50000INTO OUTFILE '/tmp/x' */",
    "SELECT 'a\\' /* \\ */ /*!50000INTO OUTFILE '/tmp/x' */",
    "SELECT 1 --\u00a0/*!50000INTO OUTFILE '/tmp/x' */",
    "SELECT 1 AS [a'] /*! , SLEEP(1) AS 'x' */",
], ids=["versioned-comment", "mariadb-versioned-comment", "no-version", "quote-in-hash-comment", "quote-in-line-comment",
        "quote-in-block-comment", "backslash", "minus-minus", "backslash-in-comment-too", "no-break-space",
        "quote-in-bracket-name"])
async def test_mariadb_comment_that_runs_as_code_is_refused(sql: str) -> None:
    result, build = await _run_on_mariadb(sql)
    assert result["ok"] is False
    assert "Blocked" in result["error"]
    build.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT a FROM t LIMIT 5",
    "SELECT a /* the name */ FROM t LIMIT 5",
    "SELECT `a#b` FROM `order-items` WHERE c = '#1' LIMIT 5",
    "SELECT '/*!' AS marker",
    "SELECT 1 -- see /*! in the manual",
    r"SELECT '/*!' AS marker /* \ */",
    "SELECT '[/*!' AS marker",
], ids=["plain", "plain-comment", "hash-in-quotes", "marker-in-quotes", "marker-in-comment", "backslash-in-comment",
        "bracket-in-quotes"])
async def test_mariadb_plain_reads_still_go_through(sql: str) -> None:
    _, build = await _run_on_mariadb(sql)
    build.assert_awaited_once()


def test_unclosed_block_comments_are_read_in_one_pass() -> None:
    from time import process_time

    def fastest(sql: str) -> float:
        times = []
        for _ in range(3):
            started = process_time()
            assert not eq._has_versioned_comment(sql)
            times.append(process_time() - started)
        return min(times)

    unclosed = "SELECT 1 " + "/* " * 100_000
    closed = "SELECT 1 /* " + "x* " * 100_000 + "*/"
    # A ratio, as both inputs slow down alike on a busy machine; a scan per opening mark is thousands of times slower.
    assert fastest(unclosed) < fastest(closed) * 20
