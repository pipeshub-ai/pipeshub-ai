"""A run that failed because the graph store was too busy says so in its summary (#6823).

A sync whose write timed out under indexing load ended ``lastSyncOutcome: failed`` with
``lastSyncSummary`` null: the exception came from the shared write path, which sets no summary,
so nothing told the admin why or that a resync carries on. The run now stores
``stopReason: graph_busy``, which the connector's overview already renders as a line, and never
the driver's text (it can quote the query's keys and values).
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from neo4j.exceptions import Neo4jError

from app.config.constants.arangodb import AppStatus
from app.connectors.core.constants import ConnectorStateKeys as Keys
from app.connectors.core.sync import run_context
from app.connectors.core.sync.sync_runner import SyncStartNotRecorded, run_sync_task
from tests.unit.connectors.core.test_graph_write_timeout_retry import _store_over_neo4j

pytestmark = pytest.mark.asyncio

_SECRET = "record-title-that-must-not-leak"


def _error(code: str) -> Neo4jError:
    return Neo4jError._hydrate_neo4j(code=code, message=f"terminated while writing {_SECRET}")


def _graph_provider() -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"id": "c1", "status": "SYNCING"})
    return gp


def _connector(error: Exception, summary: dict | None = None) -> MagicMock:
    connector = MagicMock()
    connector.data_entities_processor = SimpleNamespace(data_store_provider=_store_over_neo4j())

    async def run_sync() -> None:
        connector.last_sync_summary = summary
        raise error

    connector.run_sync = run_sync
    return connector


async def _stored_summary(connector: MagicMock, error: Exception) -> dict | None:
    gp = _graph_provider()
    with pytest.raises(type(error)):
        await run_sync_task(connector, "c1", gp, MagicMock())
    (idle,) = [c.args[2] for c in gp.update_node.await_args_list if c.args[2].get("status") == AppStatus.IDLE.value]
    assert idle[Keys.LAST_SYNC_OUTCOME] == "failed"
    stored = idle[Keys.LAST_SYNC_SUMMARY]
    assert stored is None or _SECRET not in stored
    return json.loads(stored) if stored else None


@pytest.mark.parametrize("code", [
    "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration",
    "Neo.TransientError.Transaction.DeadlockDetected",
])
async def test_a_run_the_graph_store_was_too_busy_for_says_why(code: str) -> None:
    error = _error(code)
    assert await _stored_summary(_connector(error), error) == {"stopReason": "graph_busy"}


async def test_a_timeout_from_another_postgres_store_is_not_the_graph() -> None:
    """A document or KV timeout is the same DbTimeout class. It is the graph only after the graph provider marked it."""
    import logging

    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.core.db.errors import DbTimeout
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    store = GraphDataStore(MagicMock(), PostgresGraphProvider(logging.getLogger("t"), MagicMock()))
    other = DbTimeout("canceling statement due to statement timeout")
    try:
        raise RuntimeError("sync failed") from other
    except RuntimeError as wrapped:
        unmarked = wrapped
    assert await _stored_summary(_connector_over(store, unmarked), unmarked) is None

    graph = DbTimeout("canceling statement due to statement timeout")
    graph.from_graph = True  # type: ignore[attr-defined]
    try:
        raise RuntimeError("sync failed") from graph
    except RuntimeError as wrapped:
        marked = wrapped
    assert await _stored_summary(_connector_over(store, marked), marked) == {"stopReason": "graph_busy"}


def _connector_over(store: object, error: Exception) -> MagicMock:
    connector = MagicMock()
    connector.data_entities_processor = SimpleNamespace(data_store_provider=store)

    async def run_sync() -> None:
        connector.last_sync_summary = None
        raise error

    connector.run_sync = run_sync
    return connector


async def test_the_failure_raised_from_a_timeout_says_why_too() -> None:
    try:
        raise RuntimeError("sync failed") from _error("Neo.ClientError.Transaction.TransactionTimedOut")
    except RuntimeError as wrapped:
        error = wrapped
    assert await _stored_summary(_connector(error), error) == {"stopReason": "graph_busy"}


async def test_the_connectors_own_counts_are_kept() -> None:
    error = _error("Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration")
    stored = await _stored_summary(_connector(error, {"pagesSaved": 3, "stopReason": "time_limit"}), error)
    assert stored == {"pagesSaved": 3, "stopReason": "graph_busy"}


@pytest.mark.parametrize("error", [
    RuntimeError("site down"),
    _error("Neo.ClientError.Statement.SyntaxError"),
])
async def test_another_failure_is_not_blamed_on_the_graph_store(error: Exception) -> None:
    assert await _stored_summary(_connector(error), error) is None


async def test_each_run_gets_its_own_timeout_budget() -> None:
    """The retry budget is per run: every write of the run shares it, and the next run starts with a full one."""
    seen: list[run_context.GraphTimeoutBudget | None] = []

    async def run_sync() -> None:
        budget = run_context.current_timeout_budget()
        seen.append(budget)
        assert budget is not None
        budget.take()

    for _ in range(2):
        connector = MagicMock()
        connector.run_sync = run_sync
        await run_sync_task(connector, "c1", _graph_provider(), MagicMock())

    assert seen[0] is not seen[1]
    assert seen[1].retries == run_context.TIMEOUT_RETRIES_PER_RUN - 1
    assert run_context.current_timeout_budget() is None


async def test_a_run_whose_start_timed_out_keeps_its_own_reason() -> None:
    """Every start-status write timed out, so the run never started: ``graph_busy`` would tell the admin that items of
    a run that never ran were left unsaved."""
    timed_out = _error("Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration")
    gp = _graph_provider()
    gp.batch_upsert_nodes = AsyncMock(side_effect=timed_out)
    run_sync = AsyncMock()
    connector = MagicMock()
    connector.data_entities_processor = SimpleNamespace(data_store_provider=_store_over_neo4j())
    connector.run_sync = run_sync
    with patch("app.connectors.core.sync.sync_runner.asyncio.sleep", new=AsyncMock()), \
            pytest.raises(SyncStartNotRecorded):
        await run_sync_task(connector, "c1", gp, MagicMock())
    run_sync.assert_not_awaited()
    (idle,) = [c.args[2] for c in gp.update_node.await_args_list if c.args[2].get("status") == AppStatus.IDLE.value]
    assert json.loads(idle[Keys.LAST_SYNC_SUMMARY]) == {"stopReason": "start_not_recorded"}
