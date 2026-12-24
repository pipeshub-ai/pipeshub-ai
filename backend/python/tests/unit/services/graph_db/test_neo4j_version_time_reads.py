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


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["count", "page"])
async def test_a_missing_pending_index_is_asked_for_again_at_most_once_a_while(read: str) -> None:
    """Its creation at schema setup failed: every pass would skip until the next start. The read creates it again (IF NOT EXISTS, a
    no-op while it populates), still skips this pass, and does not ask again on the next pass soon after."""
    from app.exceptions.graph_db_exceptions import GraphIndexNotReady
    from app.services.graph_db.version_time_queries import NEO4J_PENDING_INDEX

    provider = _provider([])
    provider._execute_hinted = AsyncMock(side_effect=GraphIndexNotReady("not online"))
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[])

    async def ask() -> object:
        return await (provider.count_version_time_pending("conn-1") if read == "count" else provider.get_version_time_pending_page("conn-1", 20))

    for _ in range(2):
        with pytest.raises(GraphIndexNotReady):
            await ask()
    assert [c.args[0] for c in provider.client.execute_query.await_args_list] == [NEO4J_PENDING_INDEX]


@pytest.mark.asyncio
async def test_a_failed_index_request_is_logged_and_the_pass_still_skips() -> None:
    from app.exceptions.graph_db_exceptions import GraphIndexNotReady

    provider = _provider([])
    provider._execute_hinted = AsyncMock(side_effect=GraphIndexNotReady("not online"))
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(side_effect=RuntimeError("store down"))
    with pytest.raises(GraphIndexNotReady):
        await provider.count_version_time_pending("conn-1")
    assert provider.client.execute_query.await_count == 1
