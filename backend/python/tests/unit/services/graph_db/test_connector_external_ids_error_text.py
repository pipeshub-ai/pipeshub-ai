"""A failed ``get_records_by_connector_external_ids`` raises ``GraphQueryError`` with a message of its own on every graph store.

A caller logs that message (``save_project_work_periods`` on a failed sprint or version save). The driver's text can quote the
query and its bound values, and an external id can be an email, so neither is in the message; the cause stays chained.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import OrgContext, bind
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider

DRIVER_TEXT = "UNWIND $external_ids AS external_id MATCH (r:Record) -- f24d-driver-text"
EXTERNAL_ID = "alice@example.com"


def _provider(backend: str, exc: Exception) -> Neo4jProvider | ArangoHTTPProvider | PostgresGraphProvider:
    logger = logging.getLogger("test.connector_external_ids_error_text")
    if backend == "neo4j":
        p = Neo4jProvider(logger, MagicMock())
        p.client = MagicMock(execute_query=AsyncMock(side_effect=exc))
    elif backend == "arango":
        p = ArangoHTTPProvider(logger, MagicMock())
        p.http_client = MagicMock(execute_aql=AsyncMock(side_effect=exc))
    else:
        p = PostgresGraphProvider.__new__(PostgresGraphProvider)
        p.logger = logger
        p._q = AsyncMock(side_effect=exc)
        p._one = AsyncMock(side_effect=exc)
    return p


@pytest.mark.parametrize("backend", ["neo4j", "arango", "postgres"])
async def test_the_raised_message_carries_neither_the_driver_text_nor_an_external_id(backend: str) -> None:
    exc = RuntimeError(f"{DRIVER_TEXT} bound {EXTERNAL_ID}")
    with bind(OrgContext("org-1", None, "job", "job:test", "t")), pytest.raises(GraphQueryError) as raised:
        await _provider(backend, exc).get_records_by_connector_external_ids("jira-1", [EXTERNAL_ID, "PROJ-2"])
    assert raised.value.__cause__ is exc
    assert DRIVER_TEXT not in str(raised.value) and EXTERNAL_ID not in str(raised.value)


async def test_arango_seeks_each_id_on_its_own() -> None:
    """``x IN @list`` keeps one of the values ArangoDB sorts as equal (an accented letter and its two-character form), so an id would be
    answered as not stored; one seek an id answers what the single read does."""
    p = _provider("arango", RuntimeError("unused"))
    p.http_client.execute_aql = AsyncMock(return_value=[])
    ids = ["caf\u00e9.py", "cafe\u0301.py"]
    with bind(OrgContext("org-1", None, "job", "job:test", "t")):
        assert await p.get_records_by_connector_external_ids("jira-1", ids) == {}
    call = p.http_client.execute_aql.await_args
    query = " ".join(call.args[0].split())
    assert "FOR external_id IN @external_ids FOR doc IN records FILTER doc.externalRecordId == external_id" in query
    assert "doc.connectorId == @connector_id" in query
    assert call.kwargs["bind_vars"]["external_ids"] == ids
