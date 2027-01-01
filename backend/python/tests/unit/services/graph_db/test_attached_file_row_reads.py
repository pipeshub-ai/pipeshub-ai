"""Every store's record query row reads a record's attached file only for a chat record: has_file falls back to it for
a chat record saved before the flag existed, and a mail's attached file is its has_attachment, never a chat file."""
from __future__ import annotations

from app.modules.retrieval.record_fields import CHAT_TYPES
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_visibility import (
    aql_live_record,
    cypher_live_record,
    sql_live_record,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.unit.services.graph_db.record_query_statements import sent_statements


def _one_line(text: str) -> str:
    return " ".join(text.split())


def test_neo4j_reads_the_attached_file_only_for_a_chat_record() -> None:
    params: dict = {}
    cypher = _one_line(Neo4jProvider._record_query_row(object.__new__(Neo4jProvider), {}, params))
    assert "attachedFile: CASE WHEN rec.recordType IN $attached_file_types THEN EXISTS {" in cypher, cypher
    # The shared live-record test: a stored isDeleted that is not a boolean (the string "false") is live.
    assert f"AND {cypher_live_record('f')} }} ELSE false END," in cypher, cypher
    assert params["attached_file_types"] == sorted(CHAT_TYPES)


def test_arango_reads_the_attached_file_only_for_a_chat_record() -> None:
    bind_vars: dict = {}
    aql = _one_line(ArangoHTTPProvider._record_query_hydration(object.__new__(ArangoHTTPProvider), {}, bind_vars))
    # A ternary: AQL runs a subquery under AND for every row.
    assert '"attachedFile": (r.recordType IN @attached_file_types) ? LENGTH(' in aql, aql
    assert f"AND {aql_live_record('af')} LIMIT 1 RETURN 1) > 0 : false," in aql, aql
    assert bind_vars["attached_file_types"] == sorted(CHAT_TYPES)


def test_postgres_reads_the_attached_file_only_for_a_chat_record() -> None:
    found = [_one_line(s) for s, tag in sent_statements().items() if tag == "graph.get_record_query_rows"]
    assert found
    for sql in found:
        assert "(CASE WHEN r.doc->>'recordType' IN ('MESSAGE') THEN EXISTS (SELECT 1 " in sql, sql
        assert f"{sql_live_record('f')}" in sql.split("AS attached_file")[0].rsplit("CASE WHEN r.doc->>'recordType'", 1)[1], sql
        assert ") ELSE false END) AS attached_file" in sql, sql
