"""A Collection (KB) item is dated by its own (file) date first, like every other record and as PostgreSQL's ``listing_ts``.

A file from September uploaded in December has createdAtTimestamp in December and sourceCreatedAtTimestamp in September:
under a December filter it is outside, on every store. The store-level cases are in
``tests/integration/graph_db/kh_author_support.check_collection_items_are_dated_by_their_own_date``.
"""
from __future__ import annotations

from app.agents.actions.knowledge_graph.ops.scope import _listing_date
from app.modules.retrieval.selection_scope import NamedNode
from app.services.graph_db.arango.arango_http_provider import _aql_kh_date
from app.services.graph_db.neo4j.neo4j_provider import _cypher_kh_date

SEP, DEC = 1_758_000_000_000, 1_766_000_000_000
KB_FILE = {"connectorName": "KB", "sourceCreatedAtTimestamp": SEP, "createdAtTimestamp": DEC}


def test_the_neo4j_date_of_a_collection_item_is_its_source_date_first() -> None:
    query = _cypher_kh_date("n", "sourceCreatedAtTimestamp", "createdAtTimestamp")
    assert "KB" not in query
    assert query.index("sourceCreatedAtTimestamp") < query.index("createdAtTimestamp", query.index("sourceCreatedAtTimestamp") + 5)


def test_the_arango_date_of_a_collection_item_is_its_source_date_first() -> None:
    query = _aql_kh_date("n", "sourceCreatedAtTimestamp", "createdAtTimestamp")
    assert "KB" not in query
    assert query == "NOT_NULL(n.sourceCreatedAtTimestamp, n.createdAtTimestamp, 0)"


def test_the_listing_date_of_a_selected_collection_file_is_its_source_date() -> None:
    for by_ingest in (True, False):
        assert _listing_date(KB_FILE, "sourceCreatedAtTimestamp", "createdAtTimestamp", by_ingest=by_ingest) == SEP


def test_a_collection_item_without_a_source_date_is_dated_by_when_it_was_added() -> None:
    doc = {"connectorName": "KB", "createdAtTimestamp": DEC}
    assert _listing_date(doc, "sourceCreatedAtTimestamp", "createdAtTimestamp") == DEC


def test_a_named_collection_file_reads_its_own_dates() -> None:
    named = NamedNode("records", "r1", {**KB_FILE, "sourceLastModifiedTimestamp": SEP, "updatedAtTimestamp": DEC})
    assert named.created_at == SEP and named.updated_at == SEP
