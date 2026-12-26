"""The wait for the replacement indexes at start (``_await_indexes_online``) expects an index that is still populating.

The server answers that as a failed procedure call. The step carries on and says so once at INFO
(``graph.provider.step_failed``), so the client's ``db.query.failed`` for it is DEBUG, not ERROR. Any other failure of the
same call keeps the level of its class. Only the driver call below the real client fails here.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import Neo4jError

from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.log_capture import failure_line

NOT_ONLINE = "Neo.ClientError.Procedure.ProcedureCallFailed"
DRIVER_TEXT = "Failed to invoke procedure `db.awaitIndexes`: Index record_parked_flag not online after 20 seconds"


def _provider(code: str) -> Neo4jProvider:
    client = Neo4jClient(uri="bolt://localhost:7687", username="neo4j", password="pw", database="neo4j",
                         logger=logging.getLogger("test.await_indexes.neo4j"))
    client.driver = MagicMock()
    client._run_autocommit = AsyncMock(side_effect=Neo4jError._hydrate_neo4j(code=code, message=DRIVER_TEXT))  # type: ignore[method-assign]
    provider = Neo4jProvider(logger=logging.getLogger("test.await_indexes.provider"), config_service=MagicMock())
    provider.client = client
    return provider


def _query_failed(records: list[logging.LogRecord]) -> logging.LogRecord:
    lines = [r for r in records if r.getMessage() == "db.query.failed"]
    assert len(lines) == 1, [r.getMessage() for r in records]
    return lines[0]


@pytest.mark.asyncio
async def test_an_index_still_populating_is_a_debug_query_record_and_one_info_step_line(caplog: pytest.LogCaptureFixture) -> None:
    provider = _provider(NOT_ONLINE)
    with caplog.at_level(logging.DEBUG):
        await provider._await_indexes_online(seconds=1)  # the step carries on: nothing is raised
    assert _query_failed(caplog.records).levelno == logging.DEBUG
    failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.INFO, DRIVER_TEXT)
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_another_failure_of_the_wait_keeps_its_level(caplog: pytest.LogCaptureFixture) -> None:
    provider = _provider("Neo.ClientError.Procedure.ProcedureNotFound")
    with caplog.at_level(logging.DEBUG):
        await provider._await_indexes_online(seconds=1)
    assert _query_failed(caplog.records).levelno == logging.ERROR
