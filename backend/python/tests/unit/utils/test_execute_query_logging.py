"""A SQL query's text and its rows never reach the logs, at any level.

A query carries whatever the user asked for, secrets included. The logs keep a
hash and length of the query, the connector id and the row counts instead.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

import app.sources.client.mariadb.mariadb as mariadb_module
import app.sources.client.postgres.postgres as postgres_module
import app.sources.external.snowflake.warehouse as warehouse_module
from app.utils import execute_query, sql_table_guard
from app.utils.execute_query import _execute_query_impl, query_log_ref
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_not_logged, assert_text_free
from tests.unit.utils.test_execute_query import _reachable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

MARKER = "zq-log-marker-7f3a91"
QUERY = f"SELECT id, note FROM accounts WHERE api_key = '{MARKER}'"
CONNECTOR_ID = "conn-123"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def log_records() -> Iterator[list[logging.LogRecord]]:
    """Every record the query tool and the SQL clients log, debug included. App loggers do not propagate, so
    caplog would miss them."""
    handler = _Capture()
    loggers = [execute_query.logger, mariadb_module.logger, postgres_module.logger]
    old_levels = [log.level for log in loggers]
    for log in loggers:
        log.addHandler(handler)
        log.setLevel(logging.DEBUG)
    try:
        yield handler.records
    finally:
        for log, level in zip(loggers, old_levels):
            log.removeHandler(handler)
            log.setLevel(level)


class _PostgresClient:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def get_connection_info(self) -> dict:
        return {"host": "db.example", "port": 5432, "database": "app", "user": "reader"}

    def resize_pool(self, **_kwargs: object) -> None:
        pass

    async def connect(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def execute_read_only_query(self, query: str, **_kwargs: object) -> tuple[list[str], list[tuple]]:
        assert MARKER in query
        # A quoted alias comes back as a column name, so the columns carry the marker too.
        return ["id", f"note {MARKER}"], self._rows

    async def execute_query_raw(self, query: str, **kwargs: object) -> tuple[list[str], list[tuple]]:
        return await self.execute_read_only_query(query, **kwargs)


class _MariaDBClient(_PostgresClient):
    async def execute_read_only_query(self, query: str, **kwargs: object) -> tuple[list[str], list[tuple], bool]:
        return (*await super().execute_read_only_query(query, **kwargs), False)

    async def __aenter__(self) -> "_MariaDBClient":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        pass


def _builder(client: _PostgresClient) -> staticmethod:
    class _Builder:
        def get_client(self) -> _PostgresClient:
            return client

    async def build_from_services(**_kwargs: object) -> _Builder:
        return _Builder()

    return staticmethod(build_from_services)


@pytest.mark.parametrize("source", ["postgres", "mariadb"])
@pytest.mark.parametrize("rows", [[(1, f"row holding {MARKER}")], []], ids=["rows", "no-rows"])
async def test_query_text_and_rows_stay_out_of_the_logs(
    source: str, rows: list[tuple], log_records: list[logging.LogRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    if source == "postgres":
        monkeypatch.setattr(
            postgres_module.PostgreSQLClientBuilder, "build_from_services", _builder(_PostgresClient(rows))
        )
    else:
        monkeypatch.setattr(
            mariadb_module.MariaDBClientBuilder, "build_from_services", _builder(_MariaDBClient(rows))
        )

    result = await _execute_query_impl(
        query=QUERY,
        source_name=source,
        config_service=None,  # type: ignore[arg-type]
        connector_instance_id=CONNECTOR_ID,
    )

    assert result["ok"] is True
    assert result["row_count"] == len(rows)
    assert_not_logged(log_records, MARKER)
    # What is logged instead still ties the lines of one query together.
    logged = "\n".join(r.getMessage() for r in log_records)
    assert "sha256=" in logged
    assert f"connector_id={CONNECTOR_ID}" in logged
    assert f"row_count={len(rows)}" in logged


class _DatabaseError(Exception):
    sqlstate = "22P02"


def _failing_source(source: str, error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    """The next query on ``source`` fails with ``error``, as its driver or runner raises it."""
    async def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    if source == "snowflake":
        @asynccontextmanager
        async def connector_runner(**_kwargs: object) -> AsyncIterator[SimpleNamespace]:
            yield SimpleNamespace(run=fail)

        monkeypatch.setattr(warehouse_module, "connector_runner", connector_runner)
        return
    client = _PostgresClient([])
    monkeypatch.setattr(client, "execute_read_only_query", fail)
    builder = (
        postgres_module.PostgreSQLClientBuilder if source == "postgres" else mariadb_module.MariaDBClientBuilder
    )
    monkeypatch.setattr(builder, "build_from_services", _builder(client))


@pytest.mark.parametrize("source", ["postgres", "snowflake", "mariadb"])
async def test_a_failed_query_keeps_the_database_text_out_of_the_logs(
    source: str, log_records: list[logging.LogRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the tool, so every line of the failure is read. The model still gets the text to correct its query."""
    _failing_source(source, _DatabaseError(f'invalid input syntax for type integer: "{MARKER}"'), monkeypatch)
    # A connector without table limits: one with limits already answers and logs a fixed text.
    monkeypatch.setattr(sql_table_guard, "get_sql_table_guard", sql_table_guard.default_sql_table_guard)
    tool = execute_query.create_execute_query_tool(
        config_service=MagicMock(), blob_store=MagicMock(), **_reachable(),
    )

    result = await tool.ainvoke({"query": QUERY, "source_name": source, "connector_id": "conn-1"})

    assert result["ok"] is False
    assert MARKER in result["error"]
    assert_text_free(log_records, MARKER)
    (failure,) = [r for r in log_records if r.getMessage() == "sql_query.failed"]
    fields = log_record_fields(failure)
    assert failure.levelno == logging.ERROR
    assert failure.exc_info is None and "_DatabaseError: <message omitted>" in failure.exc_text
    assert (fields["source_type"], fields["connector_id"], fields["sqlstate"]) == (source, "conn-1", "22P02")


class _Cursor:
    description = [("id",), (f"note {MARKER}",)]  # a quoted alias comes back as a column name

    async def execute(self, query: str, _params: object) -> None:
        assert MARKER in query

    async def fetchall(self) -> list[tuple]:
        return [(1, f"row holding {MARKER}")]

    async def fetchmany(self, _size: int) -> list[tuple]:
        return await self.fetchall()

    async def close(self) -> None:
        pass


class _Connection:
    connection_id = 7

    def cursor(self, **_kwargs: object) -> _Cursor:
        return _Cursor()

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class _Pool:
    @asynccontextmanager
    async def connection(self) -> AsyncIterator[_Connection]:
        yield _Connection()


async def test_mariadb_client_logs_no_query_text(log_records: list[logging.LogRecord]) -> None:
    """The real client, not a stand-in: its lines about the statement and the fetch hold no query text,
    column name or row."""
    client = object.__new__(mariadb_module.MariaDBClient)
    client._pool = _Pool()

    columns, rows = await client.execute_query_raw(QUERY)

    assert columns == ["id", f"note {MARKER}"] and len(rows) == 1  # the caller still gets them
    assert any("Fetched 1 rows" in r.getMessage() for r in log_records), "expected the fetch to log"
    assert_not_logged(log_records, MARKER)


class _FailingServer:
    """A pool, its connection and its cursor in one, for either client: the statement fails with ``error``."""

    connection_id = 7

    def __init__(self, error: Exception) -> None:
        self._error = error

    def is_closing(self) -> bool:
        return False

    @asynccontextmanager
    async def acquire(self, **_kwargs: object) -> AsyncIterator[_FailingServer]:
        yield self

    connection = transaction = acquire

    def cursor(self, **_kwargs: object) -> _FailingServer:
        return self

    async def prepare(self, _query: str, **_kwargs: object) -> None:
        raise self._error

    async def execute(self, _query: str, _params: object) -> None:
        raise self._error

    async def rollback(self) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.mark.parametrize("source", ["postgres", "mariadb"])
async def test_a_client_logs_a_failed_raw_query_without_the_database_text(
    source: str, log_records: list[logging.LogRecord]
) -> None:
    """The real clients, which log a failure before the query tool does. The caller still gets the driver's error."""
    error = _DatabaseError(f'invalid input syntax for type integer: "{MARKER}"')
    if source == "postgres":
        client = object.__new__(postgres_module.PostgreSQLClient)
        client.pool_acquire_timeout = 1.0
    else:
        client = object.__new__(mariadb_module.MariaDBClient)
    client._pool = _FailingServer(error)

    with pytest.raises(_DatabaseError) as raised:
        await client.execute_query_raw(QUERY)

    assert raised.value is error
    (failure,) = [r for r in log_records if r.levelno == logging.ERROR]
    assert failure.getMessage().endswith("Query execution failed: _DatabaseError")
    assert_text_free(log_records, MARKER)


def test_query_log_ref_is_stable_and_holds_no_text() -> None:
    ref = query_log_ref(QUERY)
    assert ref == query_log_ref(QUERY)
    assert ref != query_log_ref(QUERY + " ")
    assert MARKER not in ref
    assert ref.endswith(f"len={len(QUERY)}")
    assert query_log_ref(None) == query_log_ref("")
