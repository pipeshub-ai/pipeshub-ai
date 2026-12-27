"""A SQL query's text and its rows never reach the logs, at any level.

A query carries whatever the user asked for, secrets included. The logs keep a
hash and length of the query, the connector id and the row counts instead.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest

import app.sources.client.mariadb.mariadb as mariadb_module
import app.sources.client.postgres.postgres as postgres_module
from app.utils import execute_query
from app.utils.execute_query import _execute_query_impl, query_log_ref
from tests.support.log_capture import assert_not_logged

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


def test_query_log_ref_is_stable_and_holds_no_text() -> None:
    ref = query_log_ref(QUERY)
    assert ref == query_log_ref(QUERY)
    assert ref != query_log_ref(QUERY + " ")
    assert MARKER not in ref
    assert ref.endswith(f"len={len(QUERY)}")
    assert query_log_ref(None) == query_log_ref("")
