"""``Neo4jClient._run_and_read`` hands the server's notifications to a caller that asks for them, measured call or not.

The measured path reads the result's summary for its own figures, so it is the one that can drop the caller's ``notices``: a missing-index
hint (``HintedIndexNotFound``) would then go unseen and the recovery queries would scan the whole label.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j import neo4j_client as client_module
from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.utils import graph_call_metrics as gcm
from tests.support.log_capture import failure_line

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


async def test_a_measured_call_reads_the_summary_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The figures of the call and the notifications come from the one summary the rows' read took, not a second ``consume``."""
    monkeypatch.setattr(gcm, "metrics_enabled", lambda: True)
    runner = _runner(_summary(NO_DATA, HINT))
    notices: list[str] = []
    with gcm.graph_call("neo4j", "run", name="summary_once"):
        assert await _client()._run_and_read(runner, "RETURN 1", {}, plain=False, notices=notices) == [{"a": 1}]
    runner.run.return_value.consume.assert_awaited_once()
    assert notices == EXPECTED


async def test_a_summary_that_cannot_be_read_is_logged_at_debug_and_costs_the_figure_not_the_rows(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    runner = _runner(_summary(HINT))
    runner.run.return_value.consume = AsyncMock(side_effect=RuntimeError("summary lost secret-text"))
    client = _client()
    client.logger = logging.getLogger("tests.neo4j_run_and_read_notices")
    with caplog.at_level(logging.DEBUG):
        rows = await client._run_and_read(runner, "RETURN 1", {}, plain=False)
    assert rows == [{"a": 1}]
    fields = failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.DEBUG, "secret-text")
    assert fields["op"] == "result_summary", "the driver's text stays out of the line, in every field"


async def test_a_caller_that_asked_for_notifications_still_fails_when_the_summary_cannot_be_read() -> None:
    runner = _runner(_summary(HINT))
    runner.run.return_value.consume = AsyncMock(side_effect=RuntimeError("lost"))
    with pytest.raises(RuntimeError):
        await _client()._run_and_read(runner, "RETURN 1", {}, plain=False, notices=[])


@pytest.mark.parametrize(("available", "consumed", "expected"), [(None, 5, []), (3, 1, [4])])
async def test_the_server_time_is_noted_only_when_the_summary_gives_one(
    monkeypatch: pytest.MonkeyPatch, available: int | None, consumed: int, expected: list[int],
) -> None:
    """An unknown time is not 0 ms: a slow call must not read as proof that the server was quick."""
    summary = _summary(HINT)
    summary.result_available_after, summary.result_consumed_after = available, consumed
    noted: list[int] = []
    monkeypatch.setattr(client_module, "note_server_ms", noted.append)
    await _client()._run_and_read(_runner(summary), "RETURN 1", {}, plain=False)
    assert noted == expected
