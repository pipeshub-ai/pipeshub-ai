"""The author mark on Neo4j and ArangoDB: each row carries the record's ``authorsPartial`` as stored, the author probe's
scan keeps a chat record whose mark is true or absent (an unmarked record written after the stamp still says "at least"), and the chat-author backfill's settle check stops
at the first chat record no write has marked. PostgreSQL's statements are pinned in ``test_postgres_record_query.py`` and
``test_postgres_chat_author_statements.py``."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

PROBE = Pushdown(partial_mark="authorsPartial", record_types=["MESSAGE"], sources=["SLACK"])


def test_neo4j_rows_carry_the_mark() -> None:
    row = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._record_query_row({}, {})
    assert "authorsPartial: rec.authorsPartial" in row


def test_neo4j_keeps_a_chat_record_whose_mark_is_true_or_absent() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    for hinted in (True, False):
        cypher, _ = provider._record_query_cypher(PROBE, hinted=hinted)
        assert "coalesce(rec.authorsPartial, true) = true" in cypher
        assert "authorsPartial)" not in cypher.split("WHERE", 1)[0]


async def test_neo4j_settle_check_stops_at_the_first_unmarked_chat_record() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[{"id": "r1"}])
    assert await provider.chat_records_unmarked("org-1", "app-1") is True
    cypher = provider.client.execute_query.await_args.args[0]
    params = provider.client.execute_query.await_args.kwargs["parameters"]
    assert "r.orgId = $org_id AND r.connectorId = $app_id AND r.recordType = $message" in cypher
    assert "r.authorsPartial IS NULL" in cypher and cypher.rstrip().endswith("LIMIT 1")
    assert params == {"org_id": "org-1", "app_id": "app-1", "message": "MESSAGE"}
    provider.client.execute_query = AsyncMock(return_value=[])
    assert await provider.chat_records_unmarked("org-1", "app-1") is False


async def test_arangodb_rows_carry_the_mark() -> None:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.execute_query = AsyncMock(return_value=[])
    await provider.get_record_query_rows("org-1", admitted=AdmittedIds.for_system_job("org-1", ["r1"]), pushdown=Pushdown())
    assert '"authorsPartial": r.authorsPartial' in provider.execute_query.await_args.args[0]


def test_arangodb_keeps_a_chat_record_whose_mark_is_true_or_absent() -> None:
    aql, _ = ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(PROBE)
    assert "rec.authorsPartial != false" in aql
    assert "indexHint" not in aql.split("FILTER", 1)[0]


async def test_arangodb_settle_check_stops_at_the_first_unmarked_chat_record() -> None:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(return_value=["r1"])
    assert await provider.chat_records_unmarked("org-1", "app-1") is True
    aql, binds = provider.http_client.execute_aql.await_args.args
    assert "r.orgId == @org_id AND r.connectorId == @app_id AND r.recordType == @message" in aql
    assert "r.authorsPartial == null" in aql and "LIMIT 1" in aql
    assert binds == {"@records": "records", "org_id": "org-1", "app_id": "app-1", "message": "MESSAGE"}
