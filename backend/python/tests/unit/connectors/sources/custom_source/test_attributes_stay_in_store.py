"""The attributes a custom source declares are stored on their record: no shared stored content and no index holds them yet."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.sources.custom_source import attributes as schema
from app.connectors.sources.custom_source import contract
from app.models.entities import FileRecord, RecordType
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.record_index.catalog import AttributeCatalog
from app.modules.record_index.document import build_document
from app.modules.transformers.blob_storage import BlobStorage
from app.modules.transformers.transformer import TransformContext
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    import pytest

ORG, SOURCE = "org-1", "crm-1"
VALUES = {f"{SOURCE}/region": "emea-word", f"{SOURCE}/seats": 71234, f"{SOURCE}/endsOn": "2026-12-01"}
TOLD = ("region", "emea-word", "seats", "71234", "endsOn")


def _record() -> FileRecord:
    return FileRecord(
        id="r1", org_id=ORG, record_name="Renewal", record_type=RecordType.FILE, external_record_id="x1", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.CUSTOM_SOURCE, connector_id=SOURCE, is_file=True,
        mime_type="text/plain", extension="txt", virtual_record_id="v1", source_attributes=dict(VALUES),
    )


async def test_the_stored_content_holds_no_attribute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.paid_cache.orphan.ensure_record_alive", AsyncMock())
    storage = BlobStorage(logger=MagicMock(), config_service=MagicMock(), graph_provider=MagicMock())
    monkeypatch.setattr(storage, "_build_hierarchical_storage_path", AsyncMock(return_value="p"))
    kept = AsyncMock(return_value="p")
    monkeypatch.setattr(storage, "_store_record_dict", kept)

    await storage.apply(TransformContext(record=_record()))

    stored = kept.await_args.args[3]
    assert stored["record_name"] == "Renewal"
    assert "source_attributes" not in stored
    assert not [t for t in TOLD if t in json.dumps(stored)]


async def test_an_index_document_holds_no_attribute() -> None:
    given = contract.SchemaRequest.model_validate({"properties": [
        {"name": "region", "type": "STRING", "displayLabel": "Region", "filterable": True, "description": "Where"},
        {"name": "seats", "type": "INT", "displayLabel": "Seats", "filterable": True, "description": "How many"},
        {"name": "endsOn", "type": "DATE", "displayLabel": "End", "filterable": True, "description": "When"},
    ]}).properties
    config = InMemoryConfigService()
    await schema.Schemas(config).declare(ORG, SOURCE, given)
    catalog = AttributeCatalog(ORG)
    catalog.add(await GenerationalCatalogStore(config).load_scope(ORG, SOURCE))
    assert set(VALUES) <= set(catalog.definitions)

    row = {"_key": "r1", "recordType": "FILE", "connectorName": Connectors.CUSTOM_SOURCE.value, "connectorId": SOURCE,
           "recordGroupId": "g1", "createdAt": 1767312000000, "updatedAt": 1767312000000, "version": 1}
    built = build_document(row, org_id=ORG, record_version=1, access={}, catalog=catalog, source_attributes=VALUES)

    text = json.dumps([built.attr_kw, built.attr_num, built.attr_date])
    assert not [key for key in VALUES if key in text]
    assert not [t for t in ("emea-word", "71234") if t in text]


async def test_a_listed_record_is_kept_for_the_answer_without_its_attributes(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.actions.knowledge_graph import listing_citations as listing
    from app.agents.actions.knowledge_graph.ops import scope

    monkeypatch.setattr(scope, "ids_by_turn_filters", AsyncMock(return_value=None))
    monkeypatch.setattr(listing, "resolve_frontend_url", AsyncMock(return_value="https://pipeshub.example.com"))
    monkeypatch.setattr(listing, "attach_connector_instance_names", AsyncMock())
    monkeypatch.setattr(listing, "learn_app_types", AsyncMock())
    row = {"_key": "r1", "orgId": ORG, "recordName": "Renewal", "connectorId": SOURCE,
           "connectorName": Connectors.CUSTOM_SOURCE.value, "sourceAttributes": json.dumps(VALUES)}
    graph = MagicMock(get_records_by_record_ids=AsyncMock(return_value=[row]))
    state: dict = {}

    assert await listing.cite_listed_records(state, graph, ORG, {"r1": "Created 2026-12-01"})

    kept = json.dumps(state["tool_records"])
    assert "Renewal" in kept
    assert not [t for t in TOLD if t in kept]
