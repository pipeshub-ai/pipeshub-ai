"""The version-time runner's Neo4j reads are background work: without their index (missing, or still populating after an
upgrade) they are skipped for the pass rather than run as the planner's own plan, a scan of the record label."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider(rows: list) -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(spec=logging.Logger), MagicMock())
    provider._execute_hinted = AsyncMock(return_value=rows)
    return provider


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [None, (5, "k-5")])
async def test_the_pending_page_is_read_only_through_its_index(before: tuple | None) -> None:
    provider = _provider([])
    await provider.get_version_time_pending_page("conn-1", 20, before)
    assert provider._execute_hinted.await_args_list
    assert all(c.kwargs.get("background") is True for c in provider._execute_hinted.await_args_list)


@pytest.mark.asyncio
async def test_the_pending_count_is_read_only_through_its_index() -> None:
    provider = _provider([{"n": 0}])
    await provider.count_version_time_pending("conn-1")
    assert provider._execute_hinted.await_args.kwargs.get("background") is True
