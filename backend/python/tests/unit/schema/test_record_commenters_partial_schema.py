"""``commentersPartial`` on a record: a boolean the record schema accepts on every store, never null, kept out of API
records, and indexed on (org, true) by each store for the record query's commenter probe."""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.data_processor.commenters import COMMENTERS_PARTIAL_FIELD
from app.schema.arango.documents import RECORD_SCHEMA_GENERATION, record_schema
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError
from app.services.graph_db.arango import arango_http_provider as arango
from app.services.graph_db.common.utils import INTERNAL_RECORD_FIELDS
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

GRAPH_REVISIONS = Path(__file__).resolve().parents[4] / "db" / "versions" / "graph"


def test_the_field_is_a_boolean_of_generation_28() -> None:
    assert COMMENTERS_PARTIAL_FIELD == "commentersPartial"
    assert record_schema["rule"]["properties"][COMMENTERS_PARTIAL_FIELD] == {"type": "boolean"}
    assert RECORD_SCHEMA_GENERATION >= 28


@pytest.mark.parametrize("value", [True, False])
def test_a_record_write_with_the_mark_validates(value: bool) -> None:
    NodeSchemaValidator().validate_node_update("records", {COMMENTERS_PARTIAL_FIELD: value})


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_the_mark_is_never_null_nor_another_type(value: object) -> None:
    with pytest.raises(SchemaValidationError):
        NodeSchemaValidator().validate_node_update("records", {COMMENTERS_PARTIAL_FIELD: value})


def test_api_records_leave_the_mark_out() -> None:
    assert COMMENTERS_PARTIAL_FIELD in INTERNAL_RECORD_FIELDS


def test_neo4j_indexes_the_mark_by_org() -> None:
    statements = Neo4jProvider(logging.getLogger("t"), AsyncMock())._generate_performance_indexes()
    wanted = [s for s in statements if "record_org_commenters_partial" in s]
    assert wanted == ["CREATE INDEX record_org_commenters_partial IF NOT EXISTS FOR (n:Record) ON (n.orgId, n.commentersPartial)"]


def test_arangodb_indexes_the_mark_by_org_sparse() -> None:
    assert arango.RECORDS_COMMENTERS_PARTIAL_FIELDS == ("orgId", COMMENTERS_PARTIAL_FIELD)
    assert arango.RECORDS_COMMENTERS_PARTIAL_INDEX == "records_commenters_partial"


def test_postgresql_builds_a_partial_index_of_the_marked_records() -> None:
    found = {}
    for path in GRAPH_REVISIONS.glob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ONLINE_INDEXES" for t in node.targets):
                for item in getattr(node.value, "elts", []):
                    if isinstance(item, ast.Dict) and all(isinstance(v, ast.Constant) for v in item.values):
                        ix = ast.literal_eval(item)
                        found[ix["name"]] = ix
    ix = found["nodes_record_commenters_partial"]
    assert (ix["table"], ix["cols"]) == ("graph.nodes", "org_id, (id COLLATE ucs_basic)")
    assert ix["where"] == "coll = 'records' AND doc->'commentersPartial' = 'true'::jsonb"
