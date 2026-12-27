"""``get_slack_message_records_in_span`` raises on a failed read. The Slack
Workspace connector deletes the stored records a read of Slack no longer holds,
so the answer must never be an empty list standing in for an outage. The
PostgreSQL case runs against a real store (``postgres/test_lookups.py``)."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import GraphQueryError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _neo4j(error: Exception | None) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(side_effect=error) if error else AsyncMock(return_value=[])
    return p


def _arango(error: Exception | None) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(side_effect=error) if error else AsyncMock(return_value=[])
    return p


@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
class TestSpanRead:
    async def test_a_failed_read_raises(self, make) -> None:
        p = make(RuntimeError("db down at 10.0.0.5"))
        with pytest.raises(GraphQueryError) as raised:
            await p.get_slack_message_records_in_span("c", "C1", 0, 1)
        assert "10.0.0.5" not in str(raised.value)

    async def test_no_rows_is_an_empty_list(self, make) -> None:
        assert await make(None).get_slack_message_records_in_span("c", "C1", 0, 1) == []
