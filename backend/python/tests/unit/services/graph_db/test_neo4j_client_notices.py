"""``Neo4jClient.execute_query(..., notices=[...])`` fills the list with the server's notifications on every path it runs a statement by.

The recovery queries hint an index; if it is missing or still building the server says so in a notification, not an error, and the caller
falls back to a statement that cannot scan the whole label. A client that took ``notices`` but did not pass it down to where the result is read (an
auto-commit session, or a statement in an open transaction) would turn that detection off with every test around it still green. This runs the
public entry point against a driver double, so a change that drops the list anywhere between the two fails here.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

pytestmark = pytest.mark.asyncio

HINT_CODE = "Neo.ClientNotification.Schema.HintedIndexNotFound"


def _result() -> MagicMock:
    summary = MagicMock()
    summary.gql_status_objects = [MagicMock(gql_status="02000", is_notification=False), MagicMock(gql_status="01N31", is_notification=True)]
    summary.result_available_after = 2
    summary.result_consumed_after = 1
    summary.query_type = "r"
    summary.counters = None
    result = MagicMock()
    result.data = AsyncMock(return_value=[{"a": 1}])
    result.values = AsyncMock(return_value=[[1]])
    result.keys = MagicMock(return_value=["a"])
    result.consume = AsyncMock(return_value=summary)
    return result


def _client() -> tuple[Neo4jClient, MagicMock]:
    client = Neo4jClient.__new__(Neo4jClient)
    client.logger = MagicMock()
    client.database = "neo4j"
    client._active_sessions = {}
    client._session_locks = {}
    client._active_txs = {}
    client._bulk_in_txn = {}
    session = MagicMock()
    session.results = []

    async def run(*_a, **_k):  # noqa: ANN202
        session.results.append(_result())
        return session.results[-1]

    session.run = AsyncMock(side_effect=run)

    @asynccontextmanager
    async def open_session(**_kw):  # noqa: ANN202
        yield session

    client.driver = MagicMock()
    client.driver.session = open_session
    return client, session


@pytest.mark.parametrize("plain", [False, True])
async def test_an_auto_commit_statement_reports_the_servers_notifications(plain: bool) -> None:
    client, _ = _client()
    notices: list[str] = []
    rows = await client.execute_query("MATCH (n) RETURN 1 AS a", plain=plain, notices=notices)
    assert rows == [{"a": 1}]
    assert notices == [HINT_CODE], "the notification must reach the caller, or a missing hinted index goes unnoticed"


async def test_a_statement_in_an_open_transaction_reports_them_too() -> None:
    client, session = _client()
    client._active_sessions["t1"] = session
    notices: list[str] = []
    assert await client.execute_query("MATCH (n) RETURN 1 AS a", txn_id="t1", notices=notices) == [{"a": 1}]
    assert notices == [HINT_CODE]


async def test_without_a_notices_list_the_summary_is_not_read_for_it() -> None:
    client, session = _client()
    assert await client.execute_query("MATCH (n) RETURN 1 AS a") == [{"a": 1}]
    assert session.results and all(r.consume.await_count == 0 for r in session.results)
