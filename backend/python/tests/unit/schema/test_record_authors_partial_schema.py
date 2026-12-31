"""``authorsPartial`` on a record: a boolean the record schema accepts on every store, never null, kept out of API
records, named for the author role in the one table of partial marks, and indexed on (org, true) by each store for the
record query's probe."""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.base.data_processor import partial_marks
from app.schema.arango.documents import RECORD_SCHEMA_GENERATION, record_schema
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError
from app.services.graph_db.arango import arango_http_provider as arango
from app.services.graph_db.common.utils import INTERNAL_RECORD_FIELDS
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

GRAPH_REVISIONS = Path(__file__).resolve().parents[4] / "db" / "versions" / "graph"
NODE_INTERNAL_FIELDS = (Path(__file__).resolve().parents[4] / "nodejs" / "apps" / "src" / "modules" / "enterprise_search"
                        / "utils" / "internal-record-fields.ts")
FIELD = "authorsPartial"


def _online_indexes() -> dict[str, dict]:
    found = {}
    for path in GRAPH_REVISIONS.glob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ONLINE_INDEXES" for t in node.targets):
                for item in getattr(node.value, "elts", []):
                    if isinstance(item, ast.Dict) and all(isinstance(v, ast.Constant) for v in item.values):
                        ix = ast.literal_eval(item)
                        found[ix["name"]] = ix
    return found


def test_the_author_role_has_its_own_mark() -> None:
    assert partial_marks.AUTHORS_PARTIAL_FIELD == FIELD
    assert partial_marks.PARTIAL_MARK_OF[EntityRelations.AUTHORED_BY.value] == FIELD
    # One boolean per role: a record over the commenter cap leaves author questions exact, and the other way round.
    assert len(set(partial_marks.PARTIAL_MARK_OF.values())) == len(partial_marks.PARTIAL_MARK_OF)


def test_the_field_is_a_boolean_of_generation_29() -> None:
    assert record_schema["rule"]["properties"][FIELD] == {"type": "boolean"}
    assert RECORD_SCHEMA_GENERATION >= 29


@pytest.mark.parametrize("value", [True, False])
def test_a_record_write_with_the_mark_validates(value: bool) -> None:
    NodeSchemaValidator().validate_node_update("records", {FIELD: value})


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_the_mark_is_never_null_nor_another_type(value: object) -> None:
    with pytest.raises(SchemaValidationError):
        NodeSchemaValidator().validate_node_update("records", {FIELD: value})


def test_api_records_leave_the_mark_out() -> None:
    assert FIELD in INTERNAL_RECORD_FIELDS
    assert f"'{FIELD}'," in NODE_INTERNAL_FIELDS.read_text(encoding="utf-8")


def test_neo4j_indexes_the_mark_by_org() -> None:
    statements = Neo4jProvider(logging.getLogger("t"), AsyncMock())._generate_performance_indexes()
    wanted = [s for s in statements if "record_org_authors_partial" in s]
    assert wanted == ["CREATE INDEX record_org_authors_partial IF NOT EXISTS FOR (n:Record) ON (n.orgId, n.authorsPartial)"]


def test_arangodb_indexes_the_mark_by_org_sparse() -> None:
    assert arango.partial_mark_index(FIELD) == ("records_authors_partial", ["orgId", FIELD])


def test_postgresql_builds_a_partial_index_of_the_marked_records() -> None:
    ix = _online_indexes()["nodes_record_authors_partial"]
    assert (ix["table"], ix["cols"]) == ("graph.nodes", "org_id, (id COLLATE ucs_basic)")
    assert ix["where"] == "coll = 'records' AND doc->'authorsPartial' = 'true'::jsonb"


def test_every_mark_has_a_postgresql_index_spelled_as_the_probe_spells_it() -> None:
    from app.services.graph_db.postgres import record_query as pg

    found = _online_indexes()
    for field in partial_marks.PARTIAL_MARKS:
        ix = found[f"nodes_record_{partial_marks.mark_name(field)}"]
        # The probe's seed condition, on the seed's alias: the planner takes the partial index only for a condition
        # that implies its predicate.
        assert pg._partially_marked(field) == "r." + ix["where"].split(" AND ", 1)[1]
