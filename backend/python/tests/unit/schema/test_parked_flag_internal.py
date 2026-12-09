"""``parkedWhileOff`` is internal to the Neo4j provider: it is read back stripped, and a write that carries it validates. Each mechanism is tested
alone, since either one hides the other's absence."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from app.schema.node_validator import (
    INTERNAL_PROPERTIES,
    NodeSchemaValidator,
    SchemaValidationError,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def test_the_validator_exempts_the_flag_whatever_the_provider_hands_out() -> None:
    assert "parkedWhileOff" in INTERNAL_PROPERTIES
    validator = NodeSchemaValidator()
    validator.validate_node_update("records", {"parkedWhileOff": True})        # a write carrying it, or a document copied from a read
    validator.validate_node_update("records", {"parkedWhileOff": None})
    with pytest.raises(SchemaValidationError):  # a property the schema does not know is still refused
        validator.validate_node_update("records", {"notAProperty": True})


@pytest.mark.parametrize("in_place", [False, True])
def test_a_document_read_from_neo4j_never_carries_the_flag(in_place: bool) -> None:
    provider = Neo4jProvider(logging.getLogger("t"), AsyncMock())
    node = {"id": "r1", "orgId": "o", "indexingStatus": "AUTO_INDEX_OFF", "parkedWhileOff": True}
    document = provider._neo4j_to_arango_node(node, "records", in_place=in_place)
    assert "parkedWhileOff" not in document
    assert document["_key"] == "r1"
