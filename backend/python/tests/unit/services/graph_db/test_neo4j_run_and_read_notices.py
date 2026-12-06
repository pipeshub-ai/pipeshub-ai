"""``Neo4jClient._run_and_read`` hands the server's notifications to a caller that asks for them, measured call or not.

The measured path reads the result's summary for its own figures, so it is the one that can drop the caller's ``notices``: a missing-index
hint (``HintedIndexNotFound``) would then go unseen and the recovery queries would scan the whole label.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.utils import graph_call_metrics as gcm

pytestmark = pytest.mark.asyncio


def _summary(*statuses: tuple[str, bool]) -> MagicMock:
    summary = MagicMock()
    summary.result_available_after = 3
    summary.result_consumed_after = 1
    summary.query_type = "r"
    summary.counters = None
    summary.gql_status_objects = [MagicMock(gql_status=code, is_notification=notice) for code, notice in statuses]
    return summary


def _runner(summary: MagicMock) -> MagicMock:
    result = MagicMock()
    result.data = AsyncMock(return_value=[{"a": 1}])
    result.values = AsyncMock(return_value=[[1]])
    result.keys = MagicMock(return_value=["a"])
    result.consume = AsyncMock(return_value=summary)
    runner = MagicMock()
    runner.run = AsyncMock(return_value=result)
    return runner


def _client() -> Neo4jClient:
    client = Neo4jClient.__new__(Neo4jClient)
    client.logger = MagicMock()
    return client


HINT = ("01N31", True)
NO_DATA = ("02000", False)
EXPECTED = ["Neo.ClientNotification.Schema.HintedIndexNotFound"]


async def test_notices_are_returned_when_no_call_is_measured() -> None:
    notices: list[str] = []
    rows = await _client()._run_and_read(_runner(_summary(NO_DATA, HINT)), "RETURN 1", {}, plain=False, notices=notices)
    assert rows == [{"a": 1}] and notices == EXPECTED


async def test_notices_are_returned_while_a_call_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    """The measured path is the one that reads the summary itself; it must still give the caller's list its codes."""
    monkeypatch.setattr(gcm, "metrics_enabled", lambda: True)
    notices: list[str] = []
    with gcm.graph_call("neo4j", "run", name="notices_test"):
        assert gcm.current_call() is not None
        rows = await _client()._run_and_read(_runner(_summary(NO_DATA, HINT)), "RETURN 1", {}, plain=False, notices=notices)
    assert rows == [{"a": 1}] and notices == EXPECTED, "a measured call must not swallow the notifications"


async def test_a_caller_that_asks_for_none_gets_the_same_rows_and_reads_the_summary_once() -> None:
    """The summary is read once, for the server time of the slow-query record (``note_server_ms``); nothing is added to the rows, and no list is filled."""
    runner = _runner(_summary(HINT))
    assert await _client()._run_and_read(runner, "RETURN 1", {}, plain=True) == [{"a": 1}]
    runner.run.return_value.consume.assert_awaited_once()
