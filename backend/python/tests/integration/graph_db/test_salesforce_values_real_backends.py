"""Salesforce custom field values on a real Neo4j, ArangoDB and PostgreSQL, with Salesforce on the writers list.

Salesforce is not a claim-writing connector: the upsert of a deal, case or task writes the values it read as the record's
``sourceAttributes``. A row whose query selected no custom field carries None and keeps what the record holds; an empty map
clears it. Taking Salesforce off the list stops the write.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.models import entities
from app.models.entities import RecordType, TicketRecord
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from tests.integration.graph_db.test_claim_writes_real_backends import store_with_claims

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

RECORDS = CollectionNames.RECORDS.value
VALUES = {"sf-1/Case.Tier__c": ["gold"], "sf-1/Case.Score__c": 3, "sf-1/Case.Escalated__c": True}


@pytest.fixture(params=["neo4j", "postgres", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    async with store_with_claims(request.param, monkeypatch) as store:
        yield store


def _case(org: str, key: str, values: dict[str, Any] | None, version: int = 1) -> TicketRecord:
    return TicketRecord(
        id=key, org_id=org, record_name="Case", external_record_id=f"500{key[:12]}", version=version,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.SALESFORCE, connector_id="sf-1",
        record_type=RecordType.CASE, indexing_status="COMPLETED", source_attributes=values, source_updated_at=1_766_000_000_000,
    )


async def _stored(provider: object, key: str) -> dict[str, Any]:
    node = await provider.get_document(key, RECORDS)
    assert node is not None
    return decode_map(node, SOURCE_ATTRIBUTES)


async def test_the_upsert_stores_the_values_it_read(graph) -> None:
    provider, org = graph
    assert entities.writes_values(Connectors.SALESFORCE) and not entities.writes_claims(Connectors.SALESFORCE)
    key = str(uuid.uuid4())
    await provider.batch_upsert_records([_case(org, key, VALUES)])
    assert await _stored(provider, key) == VALUES


async def test_a_row_read_without_values_keeps_them_and_an_empty_map_clears_them(graph) -> None:
    provider, org = graph
    key = str(uuid.uuid4())
    await provider.batch_upsert_records([_case(org, key, VALUES)])
    await provider.batch_upsert_records([_case(org, key, None, version=2)])
    assert await _stored(provider, key) == VALUES, "a row whose query selected no custom field cleared the stored values"
    await provider.batch_upsert_records([_case(org, key, {}, version=3)])
    assert await _stored(provider, key) == {}


async def test_off_the_list_the_upsert_stores_no_value(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, org = graph
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", entities.SOURCE_ATTRIBUTE_WRITERS - {Connectors.SALESFORCE})
    key = str(uuid.uuid4())
    await provider.batch_upsert_records([_case(org, key, VALUES)])
    assert await _stored(provider, key) == {}
