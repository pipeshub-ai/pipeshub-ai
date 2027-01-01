"""The PostgreSQL record query row reads the record's message node with its other type nodes: a statement-shape check."""
from __future__ import annotations

from tests.unit.services.graph_db.record_query_statements import sent_statements


def test_every_row_read_takes_the_message_node_among_the_type_nodes() -> None:
    found = [" ".join(sql.split()) for sql, tag in sent_statements().items() if tag == "graph.get_record_query_rows"]
    assert found
    for sql in found:
        typed = sql.split("e.coll = 'isOfType' AND e.to_coll IN (", 1)[1].split(")", 1)[0]
        assert "'messages'" in typed, typed


def test_every_row_read_says_whether_the_record_has_an_attached_file() -> None:
    for sql in [" ".join(s.split()) for s, tag in sent_statements().items() if tag == "graph.get_record_query_rows"]:
        assert "x.doc->>'relationshipType' = 'ATTACHMENT'" in sql and ") AS attached_file" in sql, sql
