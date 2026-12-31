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
    CandidateKey,
    Seed,
    record_query_seed,
)
from app.services.graph_db.neo4j import neo4j_provider as neo
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

PROBE = Pushdown(partial_mark="commentersPartial", record_types=["TICKET"], sources=["JIRA"])


def test_the_marked_records_are_the_start_unless_named_ids_are() -> None:
    assert record_query_seed(PROBE) == Seed("partial_mark", "commentersPartial")
    assert record_query_seed(Pushdown(partial_mark="commentersPartial", records=[["r"]])).key == "records"
    assert record_query_seed(Pushdown(record_types=["TICKET"])).key == "org"


def test_neo4j_seeks_the_marked_records_of_the_org() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    cypher, _ = provider._record_query_cypher(PROBE)
    unhinted, _ = provider._record_query_cypher(PROBE, hinted=False)
    assert "USING INDEX SEEK rec:Record(orgId, commentersPartial)" in cypher
    assert "USING INDEX" not in unhinted
    for text in (cypher, unhinted):
        assert "rec.orgId = $org_id AND rec.commentersPartial = true" in text
        assert text.count("rec.commentersPartial = true") == 2      # the start and the condition


def test_neo4j_declares_the_index_its_hint_names() -> None:
    statements = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._generate_performance_indexes()
    assert f"CREATE INDEX {neo._partial_mark_index("commentersPartial")} IF NOT EXISTS FOR (n:Record) ON (n.orgId, n.commentersPartial)" in statements


async def test_neo4j_falls_back_to_the_unhinted_scan_by_that_index() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = MagicMock()
    provider._execute_hinted = AsyncMock(return_value=[{"id": "r1", "sort_ts": 1}])
    found = await provider.get_record_query_candidates("org-1", connector_ids=["app"], pushdown=PROBE)
    assert found.keys == [CandidateKey("r1", 1)]
    assert provider._execute_hinted.await_args.kwargs["index"] == neo._partial_mark_index("commentersPartial")


def test_neo4j_leaves_other_scans_unmarked() -> None:
    cypher, _ = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._record_query_cypher(Pushdown(record_types=["TICKET"]))
    assert "commentersPartial" not in cypher


def test_arangodb_starts_from_its_index_of_the_marked_records() -> None:
    aql, _ = ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(PROBE)
    assert f'OPTIONS {{indexHint: "{arango.partial_mark_index("commentersPartial")[0]}"}}' in aql
    assert "rec.orgId == @org_id AND rec.commentersPartial == true" in aql
    assert aql.count("rec.commentersPartial == true") == 2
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
        assert f"/* pipeshub:graph.record_query_seed_{mark_name(field)} */" in pg._PARTIAL_MARK_SEEDS[field]
        assert neo._partial_mark_hint(field) == f"USING INDEX SEEK rec:Record(orgId, {field})"
