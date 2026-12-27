"""Query shapes of the Neo4j record-filter reads: each starts from what bounds it (a vrid, a person), never the org.

``get_vrid_copies`` must seek each virtual record id by its index.

Every record of an org carries the org id, so a plan that seeks ``r.orgId`` reads the whole org once per vrid. On a
10,000-record org that was 3.3 s a call, and a search for a person who authored every record timed out.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import Neo4jError

from app.services.graph_db.common.record_filter_spec import PeopleSpec
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


@pytest.mark.asyncio
async def test_copies_are_sought_by_the_virtual_record_id_index() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    await provider.get_vrid_copies("org-1", ["v1", "v2"], metadata_filters=None, time_range=None, after=None, limit=10)
    (call,) = provider.client.execute_query.await_args_list
    query = call.args[0]
    assert "USING INDEX SEEK r:Record(virtualRecordId)" in query
    assert "MATCH (r:Record {virtualRecordId: v})" in query
    assert call.kwargs["parameters"]["vrids"] == ["v1", "v2"]


@pytest.mark.asyncio
async def test_the_cursor_cuts_the_vrid_list_before_the_statement() -> None:
    """A range test on the unwound vrid (``WITH v WHERE v >= $after_v``) let the planner scan the whole virtual record
    id index once per vrid: 10M index rows for 1,000 vrids on a 10k-record org, 1.5 s a call. The list is cut in
    Python and the statement only tests equality on ``v``."""
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    await provider.get_vrid_copies("org-1", ["v1", "v2", "v3", ""], metadata_filters=None, time_range=None,
                                   after=("v2", "r5"), limit=10)
    (call,) = provider.client.execute_query.await_args_list
    query = " ".join(call.args[0].split())
    assert call.kwargs["parameters"]["vrids"] == ["v2", "v3"]
    assert "v >=" not in query and "v >" not in query and "WITH v WHERE" not in query
    assert "(v <> $after_v OR r.id > $after_id)" in query


@pytest.mark.asyncio
async def test_a_cursor_past_every_vrid_reads_nothing() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    rows = await provider.get_vrid_copies("org-1", ["v1"], metadata_filters=None, time_range=None, after=("v2", ""), limit=10)
    assert rows == []
    provider.client.execute_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_copies_fall_back_to_the_unhinted_read_while_the_index_is_missing() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    missing = Neo4jError._hydrate_neo4j(code="Neo.ClientError.Schema.IndexNotFound", message="refused")
    provider.client.execute_query = AsyncMock(side_effect=[missing, [{"id": "r1", "vrid": "v1", "connectorId": "c", "origin": "o"}]])
    rows = await provider.get_vrid_copies("org-1", ["v1"], metadata_filters=None, time_range=None, after=None, limit=10)
    assert rows == [("r1", "v1", "c", "o")]
    hinted, unhinted = (c.args[0] for c in provider.client.execute_query.await_args_list)
    assert "USING INDEX" in hinted and "USING INDEX" not in unhinted


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["page", "estimate"])
async def test_people_reads_expand_from_the_person_before_testing_records(read: str) -> None:
    """With the record tests in the expansion's MATCH the planner sought every record of the connector by index and
    joined each to the person: O(org) a call for a person with a thousand records (3.6 s at 1M records). A plain WITH
    between them is folded away by the planner, so the expansion is a subquery."""
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(return_value=[{"n": 0}] if read == "estimate" else [])
    spec = PeopleSpec(user_ids=("u1",), person_ids=(), out_types=("CREATED_BY",), in_types=())
    if read == "page":
        await provider.record_filter_page("org-1", spec, connector_ids=["c1"], after=None, limit=10)
    else:
        await provider.record_filter_estimate("org-1", spec, connector_ids=["c1"], ceiling=10)
    (call,) = provider.client.execute_query.await_args_list
    query = " ".join(call.args[0].split())
    expand = query.index("CALL { WITH p MATCH")
    records = query.index("WHERE e.edgeType IN $edge_types RETURN r } WITH r WHERE")
    assert expand < records < query.index("r.orgId = $org_id")
    assert query.count("MATCH") == 2


@pytest.mark.asyncio
async def test_the_copies_read_names_its_fallback_warning() -> None:
    """The hinted copies read passes ``warning=``: a provider whose ``_execute_hinted`` requires one must not fail the
    read (a failed copies read fails the people filter closed, to an empty answer)."""
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider._execute_hinted = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await provider.get_vrid_copies("org-1", ["v1"], metadata_filters=None, time_range=None, after=None, limit=10)
    (call,) = provider._execute_hinted.await_args_list
    assert "%s" in call.kwargs["warning"]
