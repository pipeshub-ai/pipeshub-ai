"""Source attributes live on the base record, so any connector's records can carry them (``Record.source_attributes``)."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import jsonschema

from app.config.constants.arangodb import Connectors
from app.models import entities
from app.models.entities import (
    DealRecord,
    Record,
    TicketRecord,
    parse_source_attributes,
)
from app.schema.arango.documents import record_schema, ticket_record_schema
from app.services.graph_db import attr_rev

VALUES = {"conn-1/customfield_1": 5, "conn-1/customfield_4": ["Web"]}


def _base_doc(**over: object) -> dict:
    doc = {"_key": "r1", "orgId": "org", "recordName": "R", "recordType": "TICKET", "externalRecordId": "x",
           "version": 1, "origin": "CONNECTOR", "connectorName": "JIRA", "connectorId": "conn-1",
           "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    doc.update(over)
    return doc


def test_the_record_accepts_source_attributes_and_a_connector_off_the_list_writes_none(monkeypatch) -> None:
    """Expand, then contract: a connector writes the field only once it joins the list, in a release after the one whose
    schema first takes it, so a process of the previous release never reads back a record it would refuse to write."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    record = Record.from_arango_base_record(_base_doc(sourceAttributes=parse_json(VALUES)))
    assert record.source_attributes == VALUES
    assert "sourceAttributes" not in record.to_arango_base_record()


def test_once_written_none_leaves_the_stored_value_and_empty_clears_it(monkeypatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)  # the upsert writes the map itself
    record = Record.from_arango_base_record(_base_doc())
    assert "sourceAttributes" not in record.to_arango_base_record()
    record.source_attributes = {}
    assert record.to_arango_base_record()["sourceAttributes"] is None


def test_any_record_stores_its_source_attributes_as_text_on_the_record(monkeypatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)  # the upsert writes the map itself
    record = Record.from_arango_base_record(_base_doc())
    record.source_attributes = VALUES
    stored = record.to_arango_base_record()["sourceAttributes"]
    assert isinstance(stored, str) and parse_source_attributes(stored) == VALUES
    assert Record.from_arango_base_record(_base_doc(sourceAttributes=stored)).source_attributes == VALUES
    assert Record.from_arango_base_record(_base_doc()).source_attributes is None


def test_the_record_writes_its_source_attributes_in_the_claim_writers_encoding(monkeypatch) -> None:
    """The stores' attribute prune looks for a wanted value in this text: KELVIN SIGN written as "\\u212a" held "K"
    for the reader (which compares in NFC) but not for the prune, so the record was dropped before it was evaluated."""
    from app.modules.attributes.claims import encode_map

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)  # the upsert writes the map itself
    record = Record.from_arango_base_record(_base_doc())
    record.source_attributes = {"conn-1/customfield_9": "\u212a", "conn-1/customfield_4": ["Caf\u00e9"]}
    stored = record.to_arango_base_record()["sourceAttributes"]
    assert stored == encode_map(record.source_attributes)
    assert '"K"' in stored and "\\u" not in stored and "Caf\u00e9" in stored


def test_with_the_store_clock_on_a_claim_writer_s_upsert_records_the_version_and_leaves_the_map(monkeypatch) -> None:
    """The claim writer merges the values after the upsert commits; a map written by the upsert would replace the keys
    of every other chunk."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    record = Record.from_arango_base_record(_base_doc(sourceLastModifiedTimestamp=7))
    record.source_attributes = VALUES
    stored = record.to_arango_base_record()
    assert "sourceAttributes" not in stored and stored["sourceVersion"] == 7


def test_a_ticket_keeps_them_on_the_record_not_on_the_ticket_node() -> None:
    ticket = TicketRecord.model_construct(id="t1", org_id="org", source_attributes=VALUES)
    assert "sourceAttributes" not in TicketRecord.to_arango_record(ticket)
    restored = TicketRecord.from_arango_record({"_key": "t1"}, _base_doc(sourceAttributes=parse_json(VALUES)))
    assert restored.source_attributes == VALUES


def test_a_deal_reads_them_back_too() -> None:
    restored = DealRecord.from_arango_record({"_key": "r1"}, _base_doc(recordType="DEAL", sourceAttributes=parse_json(VALUES)))
    assert restored.source_attributes == VALUES


def test_the_record_schema_takes_them_and_the_ticket_schema_no_longer_names_them() -> None:
    assert record_schema["rule"]["properties"]["sourceAttributes"] == {"type": ["string", "null"]}
    assert "sourceAttributes" not in ticket_record_schema["rule"]["properties"]
    jsonschema.validate({"sourceAttributes": parse_json(VALUES)},
                        {"type": "object", "properties": {"sourceAttributes": record_schema["rule"]["properties"]["sourceAttributes"]}})


def test_every_record_reader_reads_source_attributes() -> None:
    """A record type whose reader drops them would lose a connector's attributes on every refresh."""
    tree = ast.parse(Path(inspect.getfile(entities)).read_text())
    readers = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
               and f.name in ("from_arango_record", "from_arango_base_record")]
    assert len(readers) > 10
    missing = [f.lineno for f in readers if "source_attributes" not in ast.unparse(f)]
    assert not missing, f"readers at lines {missing} drop source_attributes"


def parse_json(values: dict) -> str:
    import json

    return json.dumps(values, sort_keys=True)


def test_a_custom_source_writes_them_already_and_no_other_connector_does(monkeypatch) -> None:
    """The one exception to the switch: the previous release refuses a custom source's record with or without the
    field (its schema does not know the connector), so writing it adds no way for a rollback to fail."""
    record = Record.from_arango_base_record(_base_doc(connectorName="CUSTOM SOURCE"))
    record.source_attributes = VALUES
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    assert parse_source_attributes(record.to_arango_base_record()["sourceAttributes"]) == VALUES
    record.source_attributes = {}
    assert record.to_arango_base_record()["sourceAttributes"] is None
