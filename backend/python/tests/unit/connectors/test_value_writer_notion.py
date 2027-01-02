"""Notion (the workspace connector) is on the source attribute writers list: its data source row property values are written as claims. The personal Notion connector is a separate connector type and joins in its own change."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models import entities
from app.models.entities import RecordType, TicketRecord
from app.services.graph_db import attr_rev

if TYPE_CHECKING:
    import pytest


def _ticket(connector: Connectors) -> TicketRecord:
    return TicketRecord(
        id="t1", org_id="org", record_name="Ticket", external_record_id="ext-1", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id="conn-1",
        record_type=RecordType.TICKET, indexing_status="COMPLETED", source_attributes={"conn-1/f1": ["a"]},
        source_updated_at=5,
    )


def test_notion_is_on_the_list() -> None:
    assert Connectors.NOTION in entities.SOURCE_ATTRIBUTE_WRITERS
    assert entities.writes_values(Connectors.NOTION) and entities.writes_values(Connectors.NOTION.value)
    assert not entities.writes_values(Connectors.NOTION_PERSONAL)


def test_notion_values_go_through_the_claim_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the store clock on, the upsert records only the version the values were read at; the claim writer merges
    the values after it commits."""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    assert entities.writes_claims(Connectors.NOTION)
    stored = _ticket(Connectors.NOTION).to_arango_base_record()
    assert stored["sourceVersion"] == 5 and "sourceAttributes" not in stored


def test_taking_notion_off_the_list_stops_its_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", entities.SOURCE_ATTRIBUTE_WRITERS - {Connectors.NOTION})
    assert not entities.writes_values(Connectors.NOTION) and not entities.writes_claims(Connectors.NOTION)
    stored = _ticket(Connectors.NOTION).to_arango_base_record()
    assert "sourceAttributes" not in stored and "sourceVersion" not in stored
