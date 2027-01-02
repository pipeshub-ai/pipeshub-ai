"""Salesforce is on the source attribute writers list: its custom field values are written on the upsert. Every Salesforce custom field is restricted, so its values are stored but never indexed or shown."""

from __future__ import annotations

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models import entities
from app.models.entities import RecordType, TicketRecord
from app.modules.attributes.claims import decode_map
from app.services.graph_db import attr_rev


def _ticket(connector: Connectors) -> TicketRecord:
    return TicketRecord(
        id="t1", org_id="org", record_name="Ticket", external_record_id="ext-1", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id="conn-1",
        record_type=RecordType.TICKET, indexing_status="COMPLETED", source_attributes={"conn-1/f1": ["a"]},
        source_updated_at=5,
    )


def test_salesforce_is_on_the_list() -> None:
    assert Connectors.SALESFORCE in entities.SOURCE_ATTRIBUTE_WRITERS
    assert entities.writes_values(Connectors.SALESFORCE) and entities.writes_values(Connectors.SALESFORCE.value)


@pytest.mark.parametrize("clock", [False, True])
def test_salesforce_upsert_writes_the_map_itself(monkeypatch: pytest.MonkeyPatch, clock: bool) -> None:
    """Salesforce is not a claim-writing connector: its upsert writes the values it read, whatever the store clock."""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", clock)
    assert not entities.writes_claims(Connectors.SALESFORCE)
    stored = _ticket(Connectors.SALESFORCE).to_arango_base_record()
    assert decode_map(stored, "sourceAttributes") == {"conn-1/f1": ["a"]}


def test_taking_salesforce_off_the_list_stops_its_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", entities.SOURCE_ATTRIBUTE_WRITERS - {Connectors.SALESFORCE})
    assert not entities.writes_values(Connectors.SALESFORCE)
    assert "sourceAttributes" not in _ticket(Connectors.SALESFORCE).to_arango_base_record()
