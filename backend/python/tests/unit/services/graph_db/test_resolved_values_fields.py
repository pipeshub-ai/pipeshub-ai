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


def test_an_arango_delete_of_a_record_removes_its_values_in_the_same_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    removed = f"REMOVE rv IN {attr_rev.RECORD_VALUES}"
    assert removed in arango._aql_log_removed(RECORDS)
    assert removed in arango._aql_remove_record_values(RECORDS)
    for other in (CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value, CollectionNames.FILES.value):
        assert attr_rev.RECORD_VALUES not in arango._aql_log_removed(other)
        assert arango._aql_remove_record_values(other) == ""


def test_with_the_release_switch_off_an_arango_delete_names_no_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    assert arango._aql_log_removed(RECORDS) == ""
    assert arango._aql_remove_record_values(RECORDS) == ""
