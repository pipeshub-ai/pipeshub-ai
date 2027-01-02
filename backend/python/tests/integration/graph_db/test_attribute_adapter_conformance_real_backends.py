"""Every connector attribute adapter's values on a real Neo4j, PostgreSQL and ArangoDB.

For each conformance case (``tests/unit/connectors/attributes/cases.py``): the adapter's first chunk is written through
``GraphDataStore.write_claim_chunk`` after the records' upsert, read back from the store, and each record's reader
document is built from what the store holds. The stored claims are exactly the adapter's values, and twin worlds that
differ only in fields the source hides from some reader give identical reader documents.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models import entities
from app.models.entities import RecordType, TicketRecord
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from app.modules.attributes.values_pass import ChunkRead, chunk_is_current
from app.modules.record_index.catalog import AttributeCatalog
from app.modules.record_index.document import build_document
from tests.integration.graph_db.test_claim_writes_real_backends import store_with_claims
from tests.unit.connectors.attributes.cases import CASES

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tests.unit.connectors.attributes.conformance import ConformanceCase, World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("adapter-conformance-it")

RECORDS = CollectionNames.RECORDS.value
READ_AT = 1_766_000_000_000


@pytest.fixture(params=["neo4j", "postgres", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    async with store_with_claims(request.param, monkeypatch) as store:
        yield store


def _ticket(org: str, case: ConformanceCase, key: str) -> TicketRecord:
    # The claim writer is chosen by connector name; every case writes as a claim-writing connector would.
    return TicketRecord(
        id=key, org_id=org, record_name="Record", external_record_id=f"ext-{key}", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=case.connector_id,
        record_type=RecordType.TICKET, indexing_status="COMPLETED", source_attributes={}, source_updated_at=READ_AT,
    )


async def _write_world(provider: object, org: str, case: ConformanceCase, world: World) -> tuple[AttributeCatalog, list[dict[str, Any]]]:
    """The world's records upserted and their chunk 1 written as the kit writes it; the stored nodes read back."""
    definitions, records = world
    found = case.kit.definitions(definitions)
    ids = [str(uuid.uuid4()) for _ in records]
    await provider.batch_upsert_records([_ticket(org, case, key) for key in ids])
    reads = [ChunkRead(key, case.kit.values(r, found.fetched), READ_AT, found.read_gen) for key, r in zip(ids, records, strict=True)]
    written = await case.kit.write_first_chunk(GraphDataStore(logger, provider), found.fetched.values(), reads, logger)
    assert written
    nodes = [await provider.get_document(key, RECORDS) for key in ids]
    for node, read in zip(nodes, reads, strict=True):
        assert node is not None and chunk_is_current(node, 1)
        assert decode_map(node, SOURCE_ATTRIBUTES) == dict(read.values), "the stored claims are not the adapter's values"
    catalog = AttributeCatalog(org_id=org)
    catalog.add(found.definitions)
    return catalog, nodes


def _documents(org: str, catalog: AttributeCatalog, nodes: list[dict[str, Any]]) -> str:
    docs = []
    for i, node in enumerate(nodes):
        doc = build_document({"_key": f"r{i}"}, org_id=org, record_version=1, access={}, catalog=catalog,
                             source_attributes=decode_map(node, SOURCE_ATTRIBUTES))
        docs.append(dataclasses.asdict(doc))
    return json.dumps(docs, sort_keys=True, default=str)


@pytest.mark.parametrize("case_name", sorted(CASES))
async def test_an_adapters_first_chunk_is_stored_as_its_values(graph, case_name: str) -> None:
    provider, org = graph
    await _write_world(provider, org, CASES[case_name], CASES[case_name].world)


@pytest.mark.parametrize("case_name", sorted(CASES))
async def test_fields_hidden_from_a_reader_change_nothing_built_from_the_store(graph, case_name: str) -> None:
    provider, org = graph
    case = CASES[case_name]
    catalog, nodes = await _write_world(provider, org, case, case.world)
    base = _documents(org, catalog, nodes)
    for audience, ids in sorted(case.hidden.items()):
        if not ids:
            continue
        twin_catalog, twin_nodes = await _write_world(provider, org, case, case.twin(case.world, ids))
        assert _documents(org, twin_catalog, twin_nodes) == base, f"audience {audience}: a hidden field reached a reader"
