"""The commenter probe's scan on Neo4j and ArangoDB: it starts from the org's marked records by the store's index of them,
and every record it keeps is marked. PostgreSQL's is pinned in ``test_postgres_record_query.py``."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango import arango_http_provider as arango
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_query_rows import (
    record_query_seed,
)
from app.services.graph_db.neo4j import neo4j_provider as neo
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

PROBE = Pushdown(partial_mark="commentersPartial", record_types=["TICKET"], sources=["JIRA"])


def test_the_probe_filters_the_questions_own_scan_and_never_starts_from_the_marked_records() -> None:
    # An index of true marks cannot find an absent one, which reads as true: the scan starts where the question's does.
    assert record_query_seed(PROBE) == record_query_seed(Pushdown(record_types=["TICKET"], sources=["JIRA"]))
    assert record_query_seed(Pushdown(partial_mark="commentersPartial", records=[["r"]])).key == "records"


def test_neo4j_keeps_a_record_whose_mark_is_true_or_absent() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    for hinted in (True, False):
        cypher, _ = provider._record_query_cypher(PROBE, hinted=hinted)
        assert "coalesce(rec.commentersPartial, true) = true" in cypher
        assert "commentersPartial)" not in cypher.split("WHERE", 1)[0]       # no seek on the mark's index


def test_neo4j_declares_the_index_of_the_marks() -> None:
    statements = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._generate_performance_indexes()
    assert f"CREATE INDEX {neo._partial_mark_index('commentersPartial')} IF NOT EXISTS FOR (n:Record) ON (n.orgId, n.commentersPartial)" in statements


def test_neo4j_leaves_other_scans_unmarked() -> None:
    cypher, _ = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._record_query_cypher(Pushdown(record_types=["TICKET"]))
    assert "commentersPartial" not in cypher


def test_arangodb_keeps_a_record_whose_mark_is_true_or_absent() -> None:
    aql, _ = ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(PROBE)
    assert "rec.commentersPartial != false" in aql
    assert arango.partial_mark_index("commentersPartial")[0] not in aql
    plain, _ = ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(Pushdown(record_types=["TICKET"]))
    assert "commentersPartial" not in plain


async def test_arangodb_builds_the_sparse_index_in_the_background() -> None:
    provider = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    provider.http_client = AsyncMock()
    await provider._ensure_indexes()
    (call,) = [c for c in provider.http_client.ensure_persistent_index.await_args_list
               if c.args[0] == "records" and tuple(c.args[1]) == ("orgId", "commentersPartial")]
    assert call.kwargs == {"sparse": True, "name": arango.partial_mark_index("commentersPartial")[0], "in_background": True}


def test_one_table_names_each_roles_mark_and_every_store_derives_its_index_from_it() -> None:
    from app.config.constants.arangodb import EntityRelations
    from app.connectors.core.base.data_processor.partial_marks import (
        PARTIAL_MARK_OF,
        mark_name,
        partial_mark,
    )
    from app.services.graph_db.postgres import record_query as pg

    assert dict(PARTIAL_MARK_OF) == {EntityRelations.COMMENTED_BY.value: "commentersPartial",
                                    EntityRelations.AUTHORED_BY.value: "authorsPartial"}
    assert mark_name("commentersPartial") == "commenters_partial"
    for spelled in ("commenterCount", "rec.x = true OR true", ""):
        with pytest.raises(ValueError):
            partial_mark(spelled)
    for field in PARTIAL_MARK_OF.values():
        assert pg._partially_marked(field) == f"r.doc->'{field}' IS DISTINCT FROM 'false'::jsonb"
        assert neo._partial_mark_index(field) == f"record_org_{mark_name(field)}"
