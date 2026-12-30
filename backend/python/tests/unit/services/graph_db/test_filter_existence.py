import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.support.log_capture import assert_not_logged, failure_line

FILTERS = {"orgId": "org-1", "recordGroupId": "repo-1"}
IN_FILTERS = {
    "indexingStatus": [
        ProgressStatus.NOT_STARTED.value,
        ProgressStatus.QUEUED.value,
        ProgressStatus.IN_PROGRESS.value,
    ]
}


@pytest.mark.asyncio
async def test_arango_existence_query_stops_after_first_match() -> None:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = AsyncMock()
    provider.http_client.execute_aql.return_value = [1]
    provider.http_client.get_indexes.return_value = [
        {"type": "persistent", "fields": ["orgId", "recordGroupId", "indexingStatus"], "name": "idx_repo"},
    ]

    exists = await provider.has_nodes_by_filters(
        collection=CollectionNames.RECORDS.value,
        filters=FILTERS,
        in_filters=IN_FILTERS,
        transaction="txn-1",
    )

    assert exists is True
    query = provider.http_client.execute_aql.await_args.args[0]
    assert "LIMIT 1" in query
    assert "COLLECT WITH COUNT" not in query
    # A drained repository has no match: without the hint the optimizer may read the org's records to say so.
    assert "OPTIONS { indexHint: @repository_index }" in query
    assert provider.http_client.execute_aql.await_args.kwargs == {
        "bind_vars": {
            "filter_orgId": "org-1",
            "filter_recordGroupId": "repo-1",
            "in_filter_indexingStatus": IN_FILTERS["indexingStatus"],
            "repository_index": "idx_repo",
        },
        "txn_id": "txn-1",
    }


@pytest.mark.asyncio
async def test_arango_existence_query_runs_unhinted_when_the_index_list_fails(caplog: pytest.LogCaptureFixture) -> None:
    """The hint only speeds the read up: a failed index listing must not stop the drain check from answering."""
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.logger = logging.getLogger("test.arango_hint")
    provider.http_client = AsyncMock()
    provider.http_client.execute_aql.return_value = [1]
    provider.http_client.get_indexes.side_effect = ConnectionError("index list down at 10.0.0.7")

    with caplog.at_level(logging.DEBUG, logger="test.arango_hint"):
        assert await provider.has_nodes_by_filters(CollectionNames.RECORDS.value, FILTERS, IN_FILTERS) is True
    query = provider.http_client.execute_aql.await_args.args[0]
    assert "indexHint" not in query
    assert "repository_index" not in provider.http_client.execute_aql.await_args.kwargs["bind_vars"]
    failure_line(caplog.records, "graph.provider.failed", "unavailable", logging.WARNING, "10.0.0.7", handler="_repository_hint")
    assert_not_logged(caplog.records, "10.0.0.7")


@pytest.mark.asyncio
async def test_neo4j_existence_query_stops_after_first_match() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query.return_value = [{"matched": 1}]

    exists = await provider.has_nodes_by_filters(
        collection=CollectionNames.RECORDS.value,
        filters=FILTERS,
        in_filters=IN_FILTERS,
        transaction="txn-1",
    )

    assert exists is True
    query = provider.client.execute_query.await_args.args[0]
    assert "LIMIT 1" in query
    assert "count(node)" not in query
    assert "USING INDEX SEEK node:Record(orgId, recordGroupId, indexingStatus)" in query
    kwargs = provider.client.execute_query.await_args.kwargs
    assert kwargs["parameters"] == {
        "filter_orgId": "org-1",
        "filter_recordGroupId": "repo-1",
        "in_filter_indexingStatus": IN_FILTERS["indexingStatus"],
    }
    assert kwargs["txn_id"] == "txn-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_type", ["arango", "neo4j"])
async def test_existence_query_returns_false_without_matches(
    provider_type: str,
) -> None:
    if provider_type == "arango":
        provider = ArangoHTTPProvider(MagicMock(), MagicMock())
        provider.http_client = AsyncMock()
        provider.http_client.execute_aql.return_value = []
    else:
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        provider.client = AsyncMock()
        provider.client.execute_query.return_value = []

    assert (
        await provider.has_nodes_by_filters(
            collection=CollectionNames.RECORDS.value,
            filters=FILTERS,
            in_filters=IN_FILTERS,
        )
        is False
    )


def _postgres(sent: list) -> PostgresGraphProvider:
    provider = object.__new__(PostgresGraphProvider)

    class Tx:
        async def fetchval(self, sql: str, *args: object) -> int:
            sent.append((sql.split("*/")[0] + "*/", args))
            return 1

    async def q(fn, transaction=None) -> object:
        return await fn(Tx())

    provider._q = q  # type: ignore[method-assign]
    return provider


@pytest.mark.asyncio
async def test_postgres_existence_of_a_groups_records_reads_the_index_on_the_group() -> None:
    """The generic statement cannot use the group's index under row-level security: for a drained group it reads the org."""
    sent: list = []
    with for_org("org-1", job="t"):
        assert await _postgres(sent).has_nodes_by_filters(CollectionNames.RECORDS.value, FILTERS, IN_FILTERS) is True
    assert sent == [("/* pipeshub:graph.records_exist_by_group */", ("repo-1", IN_FILTERS["indexingStatus"], "org-1"))]


@pytest.mark.asyncio
async def test_postgres_existence_of_anything_else_stays_on_the_generic_statement() -> None:
    sent: list = []
    with for_org("org-1", job="t"):
        await _postgres(sent).has_nodes_by_filters(CollectionNames.RECORDS.value, {**FILTERS, "recordType": "CODE_FILE"}, IN_FILTERS)
    assert [sql for sql, _ in sent] == ["/* pipeshub:graph.has_nodes_by_filters */"]


@pytest.mark.asyncio
async def test_postgres_existence_sends_the_statuses_to_the_exists_read() -> None:
    """The statement, not only its name (the real-store test is the full check; this one runs without docker): the statuses are bound, and the
    read stops at the first match (a count read the group's whole backlog on every finished file)."""
    sent: list = []
    provider = object.__new__(PostgresGraphProvider)

    class Tx:
        async def fetchval(self, sql: str, *args: object) -> bool:
            sent.append((sql, args))
            return False

    async def q(fn, transaction=None) -> object:
        return await fn(Tx())

    provider._q = q  # type: ignore[method-assign]
    waiting = [ProgressStatus.QUEUED.value]
    with for_org("org-1", job="t"):
        assert await provider.has_nodes_by_filters(CollectionNames.RECORDS.value, {"orgId": "org-1", "recordGroupId": "g1"},
                                                   {"indexingStatus": waiting}) is False
    (sql, args), = sent
    assert sql.endswith("SELECT graph.records_exist_by_group($1, $2, $3)") and args == ("g1", waiting, "org-1")
