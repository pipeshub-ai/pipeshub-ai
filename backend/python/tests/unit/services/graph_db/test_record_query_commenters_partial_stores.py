"""The commenter probe's scan on Neo4j and ArangoDB: the question's own scan, keeping the records whose mark is true or
absent. PostgreSQL's is pinned in ``test_postgres_record_query.py``."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_query_rows import (
    record_query_seed,
)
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


def test_neo4j_leaves_other_scans_unmarked() -> None:
    cypher, _ = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._record_query_cypher(Pushdown(record_types=["TICKET"]))
    assert "commentersPartial" not in cypher


def test_arangodb_keeps_a_record_whose_mark_is_true_or_absent() -> None:
    aql, _ = ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(PROBE)
    assert "rec.commentersPartial != false" in aql
    assert "indexHint" not in aql.split("FILTER", 1)[0]
    plain, _ = ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(Pushdown(record_types=["TICKET"]))
    assert "commentersPartial" not in plain


def test_one_table_names_each_roles_mark_and_every_store_reads_it_by_that_name() -> None:
    from app.config.constants.arangodb import EntityRelations
    from app.connectors.core.base.data_processor.partial_marks import (
        PARTIAL_MARK_OF,
        partial_mark,
    )
    from app.services.graph_db.postgres import record_query as pg

    assert dict(PARTIAL_MARK_OF) == {EntityRelations.COMMENTED_BY.value: "commentersPartial",
                                    EntityRelations.AUTHORED_BY.value: "authorsPartial"}
    for spelled in ("commenterCount", "rec.x = true OR true", ""):
        with pytest.raises(ValueError):
            partial_mark(spelled)
    for field in PARTIAL_MARK_OF.values():
        assert pg._partially_marked(field) == f"r.doc->'{field}' IS DISTINCT FROM 'false'::jsonb"
        assert f"coalesce(rec.{field}, true) = true" in neo4j_probe_of(field)
        assert f"rec.{field} != false" in arango_probe_of(field)


def neo4j_probe_of(field: str) -> str:
    return Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._record_query_cypher(
        Pushdown(partial_mark=field, record_types=["TICKET"]))[0]


def arango_probe_of(field: str) -> str:
    return ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(Pushdown(partial_mark=field, record_types=["TICKET"]))[0]
