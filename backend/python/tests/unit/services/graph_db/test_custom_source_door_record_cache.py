"""The per-person record map cache and a custom source's door: a node read closed neither reads nor files a map, so an answer
computed while the door was opening cannot be served once it has closed again."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider() -> Neo4jProvider:
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()
    provider.accessible_records_cache = MagicMock(get_or_compute_user_connector=AsyncMock(return_value={"v": "r"}))
    provider._get_virtual_ids_for_connector = AsyncMock(return_value={"v": "r"})
    return provider


async def test_a_closed_door_reads_and_files_nothing() -> None:
    provider = _provider()
    assert await provider._get_connector_virtual_ids_cached("u", "o", "c", None, door="") == {}
    provider.accessible_records_cache.get_or_compute_user_connector.assert_not_awaited()
    provider._get_virtual_ids_for_connector.assert_not_awaited()


async def test_the_field_names_the_door_only_for_a_custom_source() -> None:
    provider = _provider()
    cached = provider.accessible_records_cache.get_or_compute_user_connector
    await provider._get_connector_virtual_ids_cached("u", "o", "c", None, door="u\x1fa\x1f1")
    assert cached.await_args.args[2] == "u\x1fu\x1fa\x1f1"
    await provider._get_connector_virtual_ids_cached("u", "o", "c", None)
    assert cached.await_args.args[2] == "u"
