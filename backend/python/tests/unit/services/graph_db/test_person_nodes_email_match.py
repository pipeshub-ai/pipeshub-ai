"""get_person_nodes finds an asked person's mates by email. Outsiders (person nodes) are stored with the email
lowercased, so their match is exact and served by the (orgId, email) unique index: a function on the stored
email would read every correspondent of the org on each call. Members keep the case-insensitive match."""
from __future__ import annotations

import logging
import re
from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


async def test_neo4j_matches_outsiders_by_the_stored_email() -> None:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=[])
    await p.get_person_nodes("org", ["p1"])
    query = p.client.execute_query.await_args.args[0]
    assert re.search(r"MATCH \(n:Person\) WHERE n\.orgId = \$org_id AND n\.email IN emails", query)
    assert re.search(r"MATCH \(n:User\) WHERE n\.orgId = \$org_id AND toLower\(n\.email\) IN emails", query)


async def test_arango_matches_outsiders_by_the_stored_email() -> None:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.execute_query = AsyncMock(return_value=[])
    await p.get_person_nodes("org", ["p1"])
    query = p.execute_query.await_args.args[0]
    outsiders = query[query.index("LET outsiders"):]
    assert "n.email IN emails" in outsiders and "LOWER(n.email)" not in outsiders
    assert "LOWER(n.email) IN emails" in query[query.index("LET members"):query.index("LET outsiders")]
