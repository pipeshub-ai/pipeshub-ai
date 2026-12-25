"""A record read before its file was replaced does not write the old content fields back.

Against a real Neo4j and a real ArangoDB, through the real ``DataSourceEntitiesProcessor``: a rename
or a move reads the record, the file is replaced (and perhaps indexed) meanwhile, and only then is
the rename or move saved.

Requires the graph stack from
deployment/docker-compose/integration/docker-compose.integration.graph-db.yml (NEO4J_IT_URI,
NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD; the defaults match it).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models.entities import FileRecord, RecordType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.in_memory_config import InMemoryConfigService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]
logger = logging.getLogger("stale-record-writes-it")
RECORDS = CollectionNames.RECORDS.value


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    try:
        provider = (
            await connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
            else await connect_arango(logger, "stale_record_writes")
        )
    except Exception as e:
        backend_unavailable(request.param, e)
    yield provider
    await provider.disconnect()


async def _world(graph: object) -> tuple[DataSourceEntitiesProcessor, str]:
    run = uuid.uuid4().hex[:10]
    org_id, kb_id, now = f"org-{run}", f"kb-{run}", get_epoch_timestamp_in_ms()
    assert await graph.batch_upsert_nodes(
        [{"id": kb_id, "orgId": org_id, "name": "Files", "type": Connectors.KNOWLEDGE_BASE.value,
          "appGroup": "Local Storage", "scope": "personal", "isActive": True,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.APPS.value,
    )
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = org_id
    producer = MagicMock()
    producer.send_messages = AsyncMock(side_effect=lambda topic, messages: [True] * len(messages))
    processor.messaging_producer = producer
    record = FileRecord(
        org_id=org_id, record_name="a.txt", record_type=RecordType.FILE, external_record_id=f"doc-{run}",
        external_revision_id="1", version=0, origin=OriginTypes.UPLOAD, connector_name=Connectors.KNOWLEDGE_BASE,
        connector_id=kb_id, is_file=True, md5_hash="old", size_in_bytes=3,
    )
    await processor.on_new_records([(record, [])])
    return processor, record.id


async def _rename(processor: DataSourceEntitiesProcessor, stale: FileRecord) -> None:
    stale.record_name = "b.txt"
    await processor.on_record_metadata_update(stale)


async def _move(processor: DataSourceEntitiesProcessor, stale: FileRecord) -> None:
    await processor.on_records_moved([(stale.external_record_id, stale, [])])


async def _save(processor: DataSourceEntitiesProcessor, stale: FileRecord) -> None:
    await processor.batch_upsert_records([stale])


async def _sync_save(processor: DataSourceEntitiesProcessor, stale: FileRecord) -> None:
    await processor.on_new_records([(stale, [])])


async def test_a_row_read_for_a_save_cannot_be_changed_before_the_commit(
    graph: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    processor, record_id = await _world(graph)
    stale = await graph.get_file_record_by_id(record_id)
    upsert, others = graph.batch_upsert_records, []

    async def meanwhile(*args: object, **kwargs: object) -> object:
        """Somebody else writes after the row was read and before it is saved."""
        other = asyncio.create_task(graph.update_node(record_id, RECORDS, {"md5Checksum": "meanwhile"}))
        others.append(other)
        done, _ = await asyncio.wait({other}, timeout=2)
        # Neo4j makes the other writer wait for the commit; ArangoDB refuses it at once.
        assert not done or other.exception() is not None or other.result() is not True
        return await upsert(*args, **kwargs)

    monkeypatch.setattr(graph, "batch_upsert_records", meanwhile)
    async with processor.data_store_provider.transaction() as tx_store:
        await tx_store.batch_upsert_records([stale])
    await asyncio.gather(*others, return_exceptions=True)
    assert others


@pytest.mark.parametrize("write", [_rename, _move, _save, _sync_save], ids=["rename", "move", "save", "sync-save"])
@pytest.mark.parametrize("checksum", [None, "new"], ids=["replaced", "replaced-and-indexed"])
async def test_a_record_read_before_a_replace_keeps_the_new_content_fields(
    graph: object, write: object, checksum: str | None,
) -> None:
    processor, record_id = await _world(graph)
    stale = await graph.get_file_record_by_id(record_id)
    assert stale.md5_hash == "old"
    # What a replace, and then indexing, leave on the record meanwhile.
    assert await graph.update_node(
        record_id, RECORDS, {"md5Checksum": checksum, "sizeInBytes": 9, "externalRevisionId": "2"}
    )

    await write(processor, stale)

    stored = await graph.get_document(record_id, RECORDS)
    assert (stored.get("md5Checksum"), stored["sizeInBytes"], stored["externalRevisionId"]) == (checksum, 9, "2")
