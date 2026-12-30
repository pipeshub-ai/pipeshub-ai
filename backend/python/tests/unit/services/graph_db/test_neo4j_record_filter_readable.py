"""Neo4j's reader walk (``record_filter_readable``), called on the real provider with a stub client: it reads the
asking user of the asked org only, answers incomplete without one, and walks with that user's gate."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider() -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=[])
    return p


@pytest.mark.asyncio
async def test_without_a_user_in_the_asked_org_the_walk_is_incomplete_and_reads_nothing() -> None:
    p = _provider()
    p.get_user_by_user_id = AsyncMock(return_value=None)  # type: ignore[method-assign]
    p._accessible_virtual_ids = AsyncMock(side_effect=AssertionError("no walk without the user"))  # type: ignore[method-assign]
    got = await p.record_filter_readable("u-1", "org-a", connector_ids=["app-1"], filters=None, time_range=None, ceiling=10)
    assert got == ([], False)
    p.get_user_by_user_id.assert_awaited_once_with("u-1", raise_on_error=True, org_id="org-a")


@pytest.mark.asyncio
async def test_the_walk_reads_the_user_and_the_gate_of_the_asked_org() -> None:
    p = _provider()
    p.get_user_by_user_id = AsyncMock(return_value={"_key": "k-1", "id": "k-1"})  # type: ignore[method-assign]
    p._accessible_virtual_ids = AsyncMock(return_value={"v2": ("r2",), "v1": ("r1",)})  # type: ignore[method-assign]
    p.get_gated_apps = AsyncMock(return_value=[])  # type: ignore[method-assign]
    got = await p.record_filter_readable("u-1", "org-a", connector_ids=["app-1"], filters=None, time_range=None, ceiling=10)
    assert got == (["v1", "v2"], True)
    p.get_user_by_user_id.assert_awaited_once_with("u-1", raise_on_error=True, org_id="org-a")
    assert p._accessible_virtual_ids.await_args.args[:2] == ("u-1", "org-a")
    p.get_gated_apps.assert_awaited_once_with("k-1", "org-a")


@pytest.mark.asyncio
async def test_past_the_ceiling_the_walk_is_incomplete() -> None:
    p = _provider()
    p.get_user_by_user_id = AsyncMock(return_value={"_key": "k-1"})  # type: ignore[method-assign]
    p._accessible_virtual_ids = AsyncMock(return_value={f"v{i}": (f"r{i}",) for i in range(3)})  # type: ignore[method-assign]
    p.get_gated_apps = AsyncMock(return_value=[])  # type: ignore[method-assign]
    got = await p.record_filter_readable("u-1", "org-a", connector_ids=["app-1"], filters=None, time_range=None, ceiling=2)
    assert got == ([], False)
