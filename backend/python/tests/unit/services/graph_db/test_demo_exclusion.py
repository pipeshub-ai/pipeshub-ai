"""Excluded apps (switched-off demo data, or any connector or Collection the caller names) are left out of what a user can search, in both
graph providers. The knowledge hub leaves them out of its gate in the service (test_knowledge_hub_service_v2)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.dated_scope import DatedRow, shared_dated_scope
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


# ---- an excluded Collection is left out of the Collection query too ----

OFF_KB = frozenset({"kb-off"})
NEO4J_KB_EXCLUSION = "NOT kb.id IN $exclude_app_ids"
ARANGO_KB_EXCLUSION = "FILTER kb._key NOT IN @exclude_app_ids"


def _neo4j_live_kb_query() -> Neo4jProvider:
    """The real Collection query over a store that answers nothing; the connector reads are stubbed."""
    provider = _neo4j()
    provider.get_gated_apps = AsyncMock(return_value=[{"id": "jira-1", "type": "JIRA"}, {"id": "kb-off", "type": "KB"}])
    provider.client.execute_query = AsyncMock(return_value=[])
    del provider._get_kb_virtual_ids
    return provider


def _arango_live_kb_query() -> ArangoHTTPProvider:
    provider = _arango()
    provider._get_user_app_ids = AsyncMock(return_value=["jira-1", "kb-off"])
    provider.http_client.execute_aql = AsyncMock(return_value=["kb-off"])
    provider.execute_query = AsyncMock(return_value=[])  # type: ignore[method-assign]
    del provider._get_kb_virtual_ids
    return provider


def _kb_query(provider) -> tuple[str, dict]:
    if isinstance(provider, Neo4jProvider):
        call = provider.client.execute_query.await_args
        return call.args[0], call.kwargs["parameters"]
    call = provider.execute_query.await_args
    return call.args[0], call.kwargs["bind_vars"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make", "clause"),
    [(_neo4j_live_kb_query, NEO4J_KB_EXCLUSION), (_arango_live_kb_query, ARANGO_KB_EXCLUSION)],
    ids=["neo4j", "arango"],
)
@pytest.mark.parametrize("filters", [None, {"kb": ["kb-off"]}, {"apps": ["kb-off", "jira-1"]}], ids=["unscoped", "kb", "apps"])
async def test_an_excluded_collection_is_left_out_of_the_collection_query(make, clause: str, filters) -> None:
    """Both grant routes (direct and through a team) of the Collection query drop the excluded app, scoped or not."""
    provider = make()
    await provider.get_accessible_virtual_record_ids("user-1", "org-1", filters, exclude_app_ids=OFF_KB)
    query, params = _kb_query(provider)
    assert query.count(clause) == 2, query
    assert params["exclude_app_ids"] == ["kb-off"]


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j_live_kb_query, _arango_live_kb_query], ids=["neo4j", "arango"])
async def test_the_collection_query_excludes_nothing_by_default(make) -> None:
    provider = make()
    await provider.get_accessible_virtual_record_ids("user-1", "org-1")
    _, params = _kb_query(provider)
    assert params["exclude_app_ids"] == []


class _PassThroughCache:
    enabled = True

    async def get_or_compute_kb(self, org_id: str, kb_id: str, loader) -> dict[str, str]:
        return await loader()

    async def get_or_compute_app_connector(self, org_id: str, connector_id: str, loader) -> dict[str, str]:
        return await loader()

    async def get_or_compute_user_connector(self, org_id: str, connector_id: str, user_id: str, loader) -> dict[str, str]:
        return await loader()


def _neo4j_cached() -> Neo4jProvider:
    provider = _neo4j()
    provider.accessible_records_cache = _PassThroughCache()
    provider.get_gated_apps = AsyncMock(
        return_value=[{"id": "jira-1", "type": "JIRA"}, {"id": "kb-off", "type": "KB"}, {"id": "kb-1", "type": "KB"}]
    )
    provider._get_virtual_ids_for_connector = AsyncMock(return_value={"v": "z"})
    provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-off", "kb-1"])
    contents = {"kb-off": {"v": "a", "only-off": "b"}, "kb-1": {"v2": "c"}}
    provider._get_kb_virtual_ids_for_kb = AsyncMock(side_effect=lambda kb_id: contents[kb_id])
    return provider


@pytest.mark.asyncio
@pytest.mark.parametrize("filters", [None, {"kb": ["kb-off", "kb-1"]}], ids=["unscoped", "scoped"])
async def test_neo4j_cached_collections_leave_out_the_excluded_one(filters) -> None:
    """The cached maps are per Collection and shared by every user, so the exclusion is applied to which Collections are read."""
    provider = _neo4j_cached()
    out = await provider.get_accessible_virtual_record_ids("user-1", "org-1", filters, exclude_app_ids=OFF_KB)
    if filters is None:
        assert out == {"v": "z", "v2": "c"}
    else:
        assert out == {"v2": "c"}
    assert [c.args[0] for c in provider._get_kb_virtual_ids_for_kb.await_args_list] == ["kb-1"]


@pytest.mark.asyncio
async def test_neo4j_cached_fallback_keeps_the_exclusion() -> None:
    provider = _neo4j_cached()
    provider._get_accessible_kb_ids = AsyncMock(side_effect=RuntimeError("store down"))
    await provider.get_accessible_virtual_record_ids("user-1", "org-1", exclude_app_ids=OFF_KB)
    assert provider._get_kb_virtual_ids.await_args.kwargs["exclude_app_ids"] == OFF_KB

# The knowledge-base leg: an excluded app that is a knowledge base gives no records, scoped or not.
KB_OFF = frozenset({"kb-1"})


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
async def test_a_timeline_read_does_not_reuse_a_collection_walk_taken_without_the_exclusion(make) -> None:
    """A timeline's reads share one walk per key, so the exclusion is part of the key: a walk that included the Collection is not reused."""
    provider = make()

    async def walk(*args, exclude_app_ids: frozenset[str] = frozenset(), **kwargs) -> list[DatedRow]:
        return [] if "kb-off" in exclude_app_ids else [DatedRow("v", "a", created=5)]

    provider._get_kb_virtual_ids = AsyncMock(side_effect=walk)
    span = {"source_created_after_ms": 0, "source_created_before_ms": 10}
    with shared_dated_scope(span):
        first = await provider.get_accessible_virtual_record_ids("user-1", "org-1", time_range=span)
        second = await provider.get_accessible_virtual_record_ids("user-1", "org-1", time_range=span, exclude_app_ids=OFF_KB)
    assert first == {"v": "a"}
    assert second == {}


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
