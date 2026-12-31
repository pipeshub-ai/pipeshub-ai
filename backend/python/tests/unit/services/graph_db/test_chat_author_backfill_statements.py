"""The statements the Neo4j and ArangoDB chat-author backfill pages send, as sent: what a mocked page result cannot show."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


async def _neo4j_page() -> str:
    provider = object.__new__(Neo4jProvider)
    provider._role_carrier_owner = "me"
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(side_effect=[[{"done": False, "free": True}], [{"mine": True, "size": 0}]])
    assert await provider.backfill_chat_authors("org-1", "app-1", limit=10) is True
    return provider.client.execute_query.await_args_list[1].args[0]


async def test_the_neo4j_page_seeks_the_connectors_index_and_never_the_orgs() -> None:
    """Left alone the planner may take ``Record(orgId, id)`` and read and sort every record of the org on every page. The page is a
    write, so it cannot go through ``_execute_hinted``; the hint is ``SEEK``, never a scan of the whole index."""
    page = " ".join((await _neo4j_page()).split())
    assert "MATCH (r:Record) USING INDEX SEEK r:Record(connectorId, id) WHERE mine AND r.connectorId = $app_id AND r.id > after" in page
    assert "ORDER BY r.connectorId, r.id LIMIT $limit" in page


async def _arango_page() -> str:
    provider = object.__new__(ArangoHTTPProvider)
    provider._role_carrier_owner = "me"
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(side_effect=[[{"after": None}], [{"mine": True, "size": 0}]])
    assert await provider.backfill_chat_authors("org-1", "app-1", limit=10) is True
    return provider.http_client.execute_aql.await_args_list[1].args[0]


async def test_the_arango_page_writes_each_chat_record_before_it_reads_its_author_edges() -> None:
    """A connector save that writes a record's authors writes the record in the same transaction. The page writes every chat record
    it read before it reads their edges, so a save that committed after the page's snapshot is a write-write conflict that fails the
    page (nothing kept, the cursor stays), and a save after the page waits for it and replaces what it copied. Without the write the
    page could copy an author beside the edges such a save wrote."""
    page = " ".join((await _arango_page()).split())
    touch = page.index("UPDATE r WITH")
    assert touch < page.index("OUTBOUND r @@relations") and touch < page.index("INBOUND r @@relations")
    assert "IN @@records" in page[touch:page.index("OUTBOUND r @@relations")]
