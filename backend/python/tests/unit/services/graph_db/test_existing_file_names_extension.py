"""The knowledge-base duplicate-name check reads each stored file's extension, not only its name and MIME type.

A file's name is stored without its extension, and some extensions share a MIME type (.ts and .tsx, .c and .h),
so name and MIME type alone made ``pair.tsx`` a duplicate of ``pair.ts``. PostgreSQL's queries run against a real
store in ``tests/integration/graph_db/postgres/test_vector_membership.py``.
"""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.utils import file_extension_key
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

ROWS = [
    {"name_lower": "pair", "mime_type": "application/typescript", "extension": "ts"},
    {"name_lower": "pair", "mime_type": "application/typescript", "extension": ".TSX"},
    {"name_lower": "notes", "mime_type": "text/plain", "extension": None},
]
WANTED = {("pair", "application/typescript", "ts"), ("pair", "application/typescript", "tsx"), ("notes", "text/plain", "")}


def _neo4j() -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=ROWS)
    return p


def _arango() -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.execute_query = AsyncMock(return_value=ROWS)
    return p


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
@pytest.mark.parametrize("parent", [None, "folder-1"], ids=["root", "folder"])
async def test_each_stored_file_is_named_with_its_extension(make, parent: str | None) -> None:
    p = make()
    assert await p._fetch_existing_file_names_in_parent("kb-1", parent) == WANTED
    query = (p.client.execute_query if isinstance(p, Neo4jProvider) else p.execute_query).await_args.args[0]
    assert "extension" in query


@pytest.mark.parametrize(("stored", "key"), [("ts", "ts"), (".TSX", "tsx"), ("", ""), (None, "")])
def test_file_extension_key(stored: object, key: str) -> None:
    assert file_extension_key(stored) == key
