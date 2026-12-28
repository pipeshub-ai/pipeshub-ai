"""Where each store keeps a record's resolved values, and the lists that keep them out of reach of readers and replacements
(``attr_rev.RESOLVED_VALUE_PROPERTIES``). The real-store behaviour is in
``tests/integration/graph_db/test_resolved_values_real_backends.py``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.modules.attributes.claims import STRIPPED, strip_claims
from app.schema.arango.documents import record_schema
from app.services.graph_db import attr_rev
from app.services.graph_db.arango import arango_http_provider as arango
from app.services.graph_db.common.utils import INTERNAL_RECORD_FIELDS, api_record
from app.services.graph_db.neo4j import neo4j_provider as neo4j
from app.services.vector_db.record_index import fence_of

if TYPE_CHECKING:
    import pytest

RV = attr_rev.RESOLVED_VALUE_PROPERTIES
RECORDS = CollectionNames.RECORDS.value


def test_the_neo4j_names_are_a_fixed_set_of_eleven() -> None:
    # property key names are database-wide on Neo4j: one per attribute key would grow without bound
    assert len(RV) == len(set(RV)) == 11
    assert all(name.startswith("rv") for name in RV)


def test_no_reader_gets_them_and_a_replacement_keeps_them() -> None:
    assert set(RV) <= set(STRIPPED)
    assert set(RV) <= INTERNAL_RECORD_FIELDS
    assert set(RV) <= set(attr_rev.RECORD_FIELDS_A_REPLACE_KEEPS)
    row = {"_key": "r1", "recordName": "x", **dict.fromkeys(RV, ["priority=high"])}
    assert strip_claims(row) == {"_key": "r1", "recordName": "x"}
    assert api_record(row) == {"_key": "r1", "recordName": "x"}


def test_the_record_schema_accepts_them() -> None:
    assert set(RV) <= set(record_schema["rule"]["properties"])


def test_a_neo4j_record_replacement_keeps_each_of_them() -> None:
    statement = neo4j._cypher_replace_keeping("n", "Record")
    assert all(f"{name}: n.{name}" in statement for name in RV)


def test_an_arango_delete_of_a_record_replaces_its_values_with_a_tombstone_in_the_same_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    # a tombstone, not a removal: the delete writes the values' key whether or not values are there, so it conflicts with a write of them
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    removed = f"REPLACE tombstone IN {attr_rev.RECORD_VALUES}"
    assert removed in arango._aql_log_removed(RECORDS)
    assert removed in arango._aql_remove_record_values(RECORDS)
    for other in (CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value, CollectionNames.FILES.value):
        assert attr_rev.RECORD_VALUES not in arango._aql_log_removed(other)
        assert arango._aql_remove_record_values(other) == ""


def test_with_the_release_switch_off_an_arango_delete_names_no_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    assert arango._aql_log_removed(RECORDS) == ""
    assert arango._aql_remove_record_values(RECORDS) == ""


def test_values_are_current_only_with_a_fence_of_the_records_revision_and_a_hash() -> None:
    fence = fence_of(3, 7)
    whole = {attr_rev.RV_FENCE: fence, attr_rev.RV_HASH: "h"}
    assert attr_rev.current_values(whole, 7) is True
    assert attr_rev.current_values({**whole, attr_rev.RV_FENCE: float(fence)}, 7.0) is True   # a JSON store's numbers
    assert attr_rev.current_values(whole, 8) is False                                          # an earlier revision's
    # a fence with no hash is no complete write (a tombstone carries neither): never the record's values
    assert attr_rev.current_values({attr_rev.RV_FENCE: fence}, 7) is False
    assert attr_rev.current_values({attr_rev.RV_HASH: "h"}, 0) is False
    assert attr_rev.current_values({"orgId": "o", "connectorId": "c", "goneAt": 1}, 0) is False
    assert attr_rev.current_values(None, 0) is False
    assert attr_rev.current_values({attr_rev.RV_FENCE: 5 << 32, attr_rev.RV_HASH: "h"}, None) is True  # absent attrRev is 0


def test_a_row_rewrites_values_of_another_revision_even_with_the_same_hash() -> None:
    def row(epoch: int, rev: int, rv_hash: str = "h") -> attr_rev.ResolvedValuesRow:
        return attr_rev.ResolvedValuesRow(key="r", connector_id="c", attr_rev=rev, fence=fence_of(epoch, rev), rv_hash=rv_hash)

    stored = row(1, 7).stored()
    assert attr_rev.rewrites(None, row(1, 7))
    assert attr_rev.rewrites(stored, row(1, 8)), "the record moved on with the same values: the fence must follow"
    assert not attr_rev.rewrites(stored, row(1, 7)), "the same write again"
    assert not attr_rev.rewrites(stored, row(2, 7)), "only the projection epoch moved: the stored values are current"
    assert attr_rev.rewrites(stored, row(1, 7, "h2"))
    assert not attr_rev.rewrites(row(3, 7).stored(), row(2, 8)), "a newer fence wrote them"
