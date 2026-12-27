"""The record-index projector's two Neo4j scans are background reads: while their index is not online they raise
``GraphIndexNotReady`` and run nothing, rather than the unhinted twin's scan of every record."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider(execute: AsyncMock) -> Neo4jProvider:
    provider = Neo4jProvider(logging.getLogger("projector-scan-test"), MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = execute
    return provider


SCANS = {
    "feed": lambda p: p.get_records_changed_since("org-1", "c1", since_ms=0, after=None, limit=10),
    "keys": lambda p: p.get_connector_record_keys("org-1", "c1", after_key=None, limit=10),
}


@pytest.mark.parametrize("scan", sorted(SCANS))
async def test_a_projector_scan_whose_index_is_populating_runs_nothing(scan: str) -> None:
    execute = AsyncMock(return_value=[{"state": "POPULATING"}])
    with pytest.raises(GraphIndexNotReady):
        await SCANS[scan](_provider(execute))
    assert [c.args[0].split()[0] for c in execute.await_args_list] == ["SHOW"]


@pytest.mark.parametrize("scan", sorted(SCANS))
async def test_a_projector_scan_whose_index_is_online_runs_hinted(scan: str) -> None:
    execute = AsyncMock(side_effect=[[{"state": "ONLINE"}], []])
    assert await SCANS[scan](_provider(execute)) == []
    assert "USING INDEX" in execute.await_args_list[-1].args[0]
