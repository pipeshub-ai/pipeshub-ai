"""``commentersPartial`` on a record: a boolean the record schema accepts on every store, never null, kept out of API
records, and indexed by no store."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.commenters import COMMENTERS_PARTIAL_FIELD
from app.schema.arango.documents import RECORD_SCHEMA_GENERATION, record_schema
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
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


# A partial mark (``commentersPartial``, and any later ``<role>Partial``) is read only as a filter on a scan the question already
# bounds: an index of true marks cannot find an absent one, which reads as true, so no store builds one; it would cost every
# record write and nothing would read it.
_A_MARK = re.compile(r"\b[a-z]+Partial\b")


def test_neo4j_builds_no_index_of_a_partial_mark() -> None:
    statements = Neo4jProvider(logging.getLogger("t"), AsyncMock())._generate_performance_indexes()
    assert [s for s in statements if _A_MARK.search(s)] == []


async def test_arangodb_builds_no_index_of_a_partial_mark() -> None:
    provider = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    provider.http_client = AsyncMock()
    await provider._ensure_indexes()
    fields = [list(c.args[1]) for c in provider.http_client.ensure_persistent_index.await_args_list if c.args[0] == "records"]
    assert fields and not [f for f in fields if any(_A_MARK.fullmatch(str(x)) for x in f)]


def test_postgresql_has_no_migration_or_surface_line_for_a_partial_mark() -> None:
    assert not [p.name for p in GRAPH_REVISIONS.glob("*.py") if _A_MARK.search(p.read_text(encoding="utf-8"))]
    snapshot = (GRAPH_REVISIONS.parents[1] / "surface.snapshot.txt").read_text(encoding="utf-8")
    assert not [ln for ln in snapshot.splitlines() if ln.startswith("index ") and re.search(r"_partial\b", ln)]
