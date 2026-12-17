"""Switched-off demo data is left out of what a user can search, in both graph providers. The knowledge hub leaves it out of its gate in the service (test_knowledge_hub_service_v2)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

OFF = frozenset({"demo-1"})


def _neo4j() -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(), MagicMock(), accessible_records_cache=None)
    provider.client = MagicMock()
    provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key-1"})
    provider.get_user_apps = AsyncMock(
        return_value=[{"id": "jira-1", "type": "JIRA"}, {"id": "demo-1", "type": "Demo"}, {"id": "kb-1", "type": "KB"}]
    )
    provider.get_gated_apps = provider.get_user_apps
    provider._get_virtual_ids_for_connector = AsyncMock(return_value={})
    provider._get_kb_virtual_ids = AsyncMock(return_value={})
    return provider


def _arango() -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = AsyncMock()
    provider.http_client.execute_aql = AsyncMock(return_value=["kb-1"])  # the KB-type lookup
    provider._get_user_app_ids = AsyncMock(return_value=["jira-1", "demo-1", "kb-1"])
    provider._get_virtual_ids_for_connector = AsyncMock(return_value={})
    provider._get_kb_virtual_ids = AsyncMock(return_value={})
    return provider


def _connectors_queried(provider) -> list[str]:
    return sorted(c.args[2] for c in provider._get_virtual_ids_for_connector.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
async def test_search_skips_the_switched_off_demo(make) -> None:
    provider = make()
    await provider.get_accessible_virtual_record_ids("user-1", "org-1", exclude_app_ids=OFF)
    assert _connectors_queried(provider) == ["jira-1"]
    provider._get_kb_virtual_ids.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
async def test_naming_the_demo_as_a_source_does_not_bring_it_back(make) -> None:
    provider = make()
    await provider.get_accessible_virtual_record_ids("user-1", "org-1", {"apps": ["demo-1"]}, exclude_app_ids=OFF)
    assert _connectors_queried(provider) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
async def test_nothing_is_left_out_by_default(make) -> None:
    provider = make()
    await provider.get_accessible_virtual_record_ids("user-1", "org-1")
    assert _connectors_queried(provider) == ["demo-1", "jira-1"]


# The knowledge-base leg: an excluded app that is a knowledge base gives no records, scoped or not.
KB_OFF = frozenset({"kb-1"})


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
@pytest.mark.parametrize("filters", [None, {"kb": ["kb-1"]}, {"apps": ["kb-1"]}], ids=["unscoped", "kb", "apps"])
@pytest.mark.parametrize("copies", [False, True], ids=["ids", "copies"])
async def test_the_knowledge_base_read_is_given_the_excluded_apps(make, filters, copies) -> None:
    provider = make()
    read = provider.get_accessible_virtual_record_copies if copies else provider.get_accessible_virtual_record_ids
    await read("user-1", "org-1", filters, exclude_app_ids=KB_OFF)
    provider._get_kb_virtual_ids.assert_awaited_once()
    assert provider._get_kb_virtual_ids.await_args.kwargs["exclude_app_ids"] == KB_OFF


@pytest.mark.asyncio
async def test_neo4j_knowledge_base_query_binds_the_exclusion() -> None:
    provider = Neo4jProvider(MagicMock(), MagicMock(), accessible_records_cache=None)
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    for kb_ids in (None, ["kb-1", "kb-2"]):
        await provider._get_kb_virtual_ids("user-1", "org-1", kb_ids, raise_on_error=True, exclude_app_ids=KB_OFF)
        query, params = provider.client.execute_query.await_args.args[0], provider.client.execute_query.await_args.kwargs["parameters"]
        # Both the direct and the team grant paths, as a bound parameter.
        assert query.count("NOT kb.id IN $exclude_app_ids") == 2
        assert params["exclude_app_ids"] == ["kb-1"]


@pytest.mark.asyncio
async def test_arango_knowledge_base_query_binds_the_exclusion() -> None:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = AsyncMock(return_value=[])
    for kb_ids in (None, ["kb-1", "kb-2"]):
        await provider._get_kb_virtual_ids("user-1", "org-1", kb_ids, raise_on_error=True, exclude_app_ids=KB_OFF)
        query, binds = provider.execute_query.await_args.args[0], provider.execute_query.await_args.kwargs["bind_vars"]
        assert query.count("FILTER kb._key NOT IN @exclude_app_ids") == 2
        assert binds["exclude_app_ids"] == ["kb-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kb_ids", [None, ["kb-1", "kb-2"]], ids=["unscoped", "scoped"])
async def test_neo4j_cached_knowledge_base_read_skips_an_excluded_one(kb_ids) -> None:
    provider = Neo4jProvider(MagicMock(), MagicMock(), accessible_records_cache=None)
    provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1", "kb-2"])
    provider.accessible_records_cache = MagicMock()
    provider.accessible_records_cache.get_or_compute_kb = AsyncMock(side_effect=lambda org, kb, compute: {f"v-{kb}": f"r-{kb}"})
    got = await provider._get_kb_virtual_ids_cached("user-1", "org-1", kb_ids, raise_on_error=True, exclude_app_ids=KB_OFF)
    assert got == {"v-kb-2": "r-kb-2"}
