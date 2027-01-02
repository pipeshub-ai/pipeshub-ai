"""The per-connector value-write allow list (``entities.SOURCE_ATTRIBUTE_WRITERS``, read through ``writes_values``).

A connector writes its records' source attribute values only while it is on the list, and its keys answer a query only
while it is on the list too: writes and answers move together, one connector at a time, so taking one off never leaves
stored values read as current ones.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.sources.zendesk import declaration as zendesk_declaration
from app.connectors.sources.zendesk.connector import (
    TICKET_GRANT_MODEL,
    TICKET_VALUES_MODEL,
    VALUE_SIDELOADS,
    ZendeskConnector,
)
from app.models import entities
from app.models.entities import RecordType, TicketRecord
from app.modules.attributes.coverage import INDEXED
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from app.modules.retrieval.record_query import attributes as attr
from app.services.graph_db import attr_rev

#: Every connector that writes source attribute values.
FAMILIES = (Connectors.JIRA, Connectors.LINEAR, Connectors.ZENDESK, Connectors.NOTION, Connectors.GITHUB,
            Connectors.SALESFORCE)
APP = Path(entities.__file__).resolve().parents[1]
#: The field id of a key each connector could have, and what a row holds to be inside that key's scope
#: (``attribute_key_scope``): its type, and for some its data source or its repository.
FIELDS: dict[Connectors, tuple[str, dict[str, str]]] = {
    Connectors.JIRA: ("f1", {"recordType": "TICKET"}),
    Connectors.LINEAR: ("f1", {"recordType": "TICKET"}),
    Connectors.ZENDESK: ("f1", {"recordType": "TICKET"}),
    Connectors.NOTION: ("ds1:f1", {"recordType": "WEBPAGE", "externalParentId": "ds1"}),
    Connectors.GITHUB: ("labels:42", {"recordType": "TICKET", "externalGroupId": "42-work-items"}),
    Connectors.SALESFORCE: ("Case.f1", {"recordType": "CASE"}),
}


def _only(monkeypatch: pytest.MonkeyPatch, *connectors: Connectors) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset(connectors))


def _ticket(connector: Connectors) -> TicketRecord:
    return TicketRecord(
        id="t1", org_id="org", record_name="Ticket", external_record_id="ext-1", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id=f"conn-{connector.name.lower()}",
        record_type=RecordType.TICKET, indexing_status="COMPLETED", source_attributes={"k/a": 1}, source_updated_at=5,
    )


def _definition(connector: Connectors) -> AttributeDefinition:
    scope = f"conn-{connector.name.lower()}"
    return AttributeDefinition(key=f"{scope}/{FIELDS[connector][0]}", label=f"{connector.name} field", type=AttributeType.KEYWORD,
                               connector_name=connector.value, connector_id=scope)


def _stored_row(connector: Connectors) -> dict[str, Any]:
    """A record inside the scope of the connector's key, with a value stored for it."""
    d = _definition(connector)
    return {"connectorId": d.connector_id, "sourceAttributes": json.dumps({d.key: "x"}), **FIELDS[connector][1]}


# ---------------------------------------------------------------- the list and its guard

def test_the_list_holds_the_connectors_that_joined_it() -> None:
    """Each connector joins in its own reviewed change: the personal GitHub connector (issue labels), then Jira Cloud
    (custom fields). GitHub Teams and the other Jira connectors are separate connector types and are not on it."""
    assert entities.SOURCE_ATTRIBUTE_WRITERS == frozenset({Connectors.GITHUB, Connectors.JIRA})
    assert {c for c in Connectors if entities.writes_values(c)} == {Connectors.GITHUB, Connectors.JIRA}
    for other in (Connectors.GITHUB_TEAMS, Connectors.JIRA_CLOUD_PERSONAL, Connectors.JIRA_DATA_CENTER,
                  Connectors.JIRA_DATA_CENTER_PERSONAL):
        assert not entities.writes_values(other), other


def test_the_list_is_read_only_through_writes_values_and_the_old_global_switch_is_gone() -> None:
    bare: list[str] = []
    for path in sorted(APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "SOURCE_ATTRIBUTES_WRITE" in text:
            bare.append(f"{path.relative_to(APP)}: SOURCE_ATTRIBUTES_WRITE")
        if "SOURCE_ATTRIBUTE_WRITERS" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            named = (isinstance(node, ast.Name) and node.id == "SOURCE_ATTRIBUTE_WRITERS") or (
                isinstance(node, ast.Attribute) and node.attr == "SOURCE_ATTRIBUTE_WRITERS")
            if not named:
                continue
            inside_helper = path == Path(entities.__file__).resolve() and any(
                isinstance(f, ast.FunctionDef) and f.name == "writes_values"
                and f.lineno <= node.lineno <= (f.end_lineno or f.lineno) for f in ast.walk(ast.parse(text)))
            if not inside_helper and not isinstance(getattr(node, "ctx", None), ast.Store):
                bare.append(f"{path.relative_to(APP)}:{node.lineno}")
    assert not bare, f"read the allow list through entities.writes_values: {bare}"


@pytest.mark.parametrize("name", [Connectors.JIRA, "JIRA", SimpleNamespace(value="JIRA")])
def test_a_connector_is_named_by_its_member_or_its_value(monkeypatch: pytest.MonkeyPatch, name: Any) -> None:  # noqa: ANN401
    _only(monkeypatch, Connectors.JIRA)
    assert entities.writes_values(name)


@pytest.mark.parametrize("name", ["Jira", "", None, "NOT A CONNECTOR", 7])
def test_a_name_that_is_no_connector_writes_nothing(monkeypatch: pytest.MonkeyPatch, name: Any) -> None:  # noqa: ANN401
    _only(monkeypatch, *FAMILIES)
    assert not entities.writes_values(name)


# ---------------------------------------------------------------- the write side

@pytest.mark.parametrize("connector", FAMILIES)
def test_with_the_list_empty_no_family_stores_a_value(monkeypatch: pytest.MonkeyPatch, connector: Connectors) -> None:
    _only(monkeypatch)
    assert "sourceAttributes" not in _ticket(connector).to_arango_base_record()
    assert not entities.writes_claims(connector)


@pytest.mark.parametrize("connector", FAMILIES)
@pytest.mark.parametrize("clock", [False, True], ids=["map_written_by_the_upsert", "claims"])
def test_one_connector_on_the_list_writes_its_values_and_no_other_does(
        monkeypatch: pytest.MonkeyPatch, connector: Connectors, clock: bool) -> None:
    _only(monkeypatch, connector)
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", clock)
    # With the store clock on, a claim writer's upsert records the version its values were read at, and the claim
    # writer merges the values after it commits.
    written = "sourceVersion" if entities.writes_claims(connector) else "sourceAttributes"
    assert _ticket(connector).to_arango_base_record()[written] is not None
    for other in FAMILIES:
        if other is not connector:
            stored = _ticket(other).to_arango_base_record()
            assert "sourceAttributes" not in stored and "sourceVersion" not in stored, other


@pytest.mark.parametrize("connector", sorted(entities.CLAIM_WRITING_CONNECTORS, key=lambda c: c.value))
def test_claims_need_the_connector_on_the_list_as_well_as_the_change_marker(
        monkeypatch: pytest.MonkeyPatch, connector: Connectors) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    _only(monkeypatch)
    assert not entities.writes_claims(connector)
    _only(monkeypatch, connector)
    assert entities.writes_claims(connector)
    assert not any(entities.writes_claims(o) for o in entities.CLAIM_WRITING_CONNECTORS if o is not connector)


def test_a_custom_source_keeps_writing_its_attributes_with_the_list_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _only(monkeypatch)
    assert _ticket(Connectors.CUSTOM_SOURCE).to_arango_base_record()["sourceAttributes"] is not None


# ---------------------------------------------------------------- Zendesk: what a ticket read asks for and keeps

@pytest.mark.parametrize("writers", [(), tuple(c for c in FAMILIES if c is not Connectors.ZENDESK)])
def test_zendesk_off_the_list_asks_for_no_sideload_rereads_nothing_and_keeps_no_value(
        monkeypatch: pytest.MonkeyPatch, writers: tuple[Connectors, ...]) -> None:
    _only(monkeypatch, *writers)
    assert ZendeskConnector._ticket_includes("users") == "users"
    assert ZendeskConnector._ticket_model() == TICKET_GRANT_MODEL
    assert zendesk_declaration.zendesk_declaration() is zendesk_declaration.ZENDESK_DECLARATION
    record = _ticket(Connectors.ZENDESK)
    record.source_attributes, record.source_version = None, None
    ZendeskConnector._set_ticket_values(SimpleNamespace(connector_name=Connectors.ZENDESK), record, {}, None, 9)
    assert record.source_attributes is None and record.source_version is None


def test_zendesk_on_the_list_asks_for_its_sideloads_and_rereads_every_ticket_once(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _only(monkeypatch, Connectors.ZENDESK)
    assert ZendeskConnector._ticket_includes("users").split(",") == ["users", *VALUE_SIDELOADS.split(",")]
    assert ZendeskConnector._ticket_model() == TICKET_VALUES_MODEL
    assert zendesk_declaration.zendesk_declaration() is zendesk_declaration.ZENDESK_DUE_DECLARATION


# ---------------------------------------------------------------- the read side

def _catalog(definitions: list[AttributeDefinition], reads: list[str]) -> ra.Catalog:
    async def load_coverage(connector_id: str) -> dict[str, str]:
        reads.append(connector_id)
        return {d.key: INDEXED for d in definitions if d.connector_id == connector_id}

    return ra.Catalog({d.key: d for d in definitions}, definitions, load_coverage)


async def test_with_the_list_empty_no_key_answers_though_its_coverage_says_indexed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stored value that no connector refreshes is unknown: never a value, never absent."""
    _only(monkeypatch)
    definitions = [_definition(c) for c in FAMILIES]
    reads: list[str] = []
    binding = await _catalog(definitions, reads).covered(attr.AttributeBinding({d.key: d for d in definitions}))
    assert binding.indexed == frozenset() and reads == []
    for connector, d in zip(FAMILIES, definitions, strict=True):
        assert not binding.answers(d.key)
        row = attr.resolve_row(_stored_row(connector), binding)
        assert row[attr.UNKNOWN] == [d.key] and row[attr.ABSENT] == [] and row[attr.VALUES] == {}


@pytest.mark.parametrize("connector", FAMILIES)
async def test_one_connector_on_the_list_answers_its_keys_and_leaves_the_others_unknown(
        monkeypatch: pytest.MonkeyPatch, connector: Connectors) -> None:
    _only(monkeypatch, connector)
    definitions = [_definition(c) for c in FAMILIES]
    reads: list[str] = []
    binding = await _catalog(definitions, reads).covered(attr.AttributeBinding({d.key: d for d in definitions}))
    mine = _definition(connector)
    assert binding.indexed == frozenset({mine.key}) and reads == [mine.connector_id]
    row = attr.resolve_row(_stored_row(connector), binding)
    assert row[attr.VALUES] == {mine.key: "x"}
    for d in definitions:
        if d.key != mine.key:
            assert not binding.answers(d.key), d.connector_name


async def test_a_custom_source_key_answers_from_its_coverage_with_the_list_empty() -> None:
    """A custom source writes its values whatever the list holds, so the reader must not hide them."""
    custom = AttributeDefinition(key="conn-custom/f1", label="Custom field", type=AttributeType.KEYWORD,
                                 connector_name=Connectors.CUSTOM_SOURCE.value, connector_id="conn-custom")
    reads: list[str] = []
    binding = await _catalog([custom], reads).covered(attr.AttributeBinding({custom.key: custom}))
    assert binding.indexed == frozenset({custom.key}) and reads == ["conn-custom"]
    assert entities.stores_values(Connectors.CUSTOM_SOURCE) and entities.stores_values("CUSTOM SOURCE")
    assert not entities.writes_values(Connectors.CUSTOM_SOURCE)
