"""A batch of moves or saves goes through while indexing writes the same records.

ArangoDB refuses a transaction's write of a document that another writer changed after the transaction began (1200,
"write-write conflict"), where Neo4j and PostgreSQL wait for the row. A folder of files that is still being indexed
when it is moved had 50 records in one transaction: indexing changed one of them during every attempt, so all six
attempts lost and the sync failed. A batch that loses is now written again in halves, down to one record.

The same holds for the connector's own document: a batch that changes the structure moves its counter last, and indexing
writes the leases of its vector work there. Losing that counter is the same conflict and gets the same answer.

Indexing is played deterministically: each time a record is written in a transaction, another writer commits a change
to the next record of the batch. So a transaction of two or more records always loses, and one of a single record
never does.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_batch_writes_under_indexing_real_arango.py -m integration
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models.entities import FileRecord, RecordGroupType, RecordType
from app.services.permissions.structure_generation import GENERATION_KEY
from tests.integration.real_graph import backend_unavailable, connect_arango
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(180)]

logger = logging.getLogger("batch-under-indexing-it")
RECORDS, RELATIONS = CollectionNames.RECORDS.value, CollectionNames.NODE_RELATIONS.value
FILES = 7


class _World:
    """One Local FS connector with a folder ``old`` of files, saved through the processor."""

    def __init__(self, graph: Any) -> None:  # noqa: ANN401
        run = uuid.uuid4().hex[:10]
        self.graph, self.org_id, self.connector_id = graph, f"org-{run}", f"localfs-{run}"
        self.processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
        self.processor.org_id = self.org_id
        self.events: list[tuple[str, dict]] = []

        async def send(_topic: str, messages: list[tuple[str, dict]]) -> list[bool]:
            self.events.extend(messages)
            return [True] * len(messages)

        producer = MagicMock()
        producer.send_messages = AsyncMock(side_effect=send)
        self.processor.messaging_producer = producer

    async def create(self) -> None:
        now = {"createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        await self.graph.batch_upsert_nodes(
            [{"_key": self.org_id, "id": self.org_id, "name": "it", "accountType": "individual", "isActive": True, **now}],
            CollectionNames.ORGS.value)
        await self.graph.batch_upsert_nodes(
            [{"_key": self.connector_id, "id": self.connector_id, "name": "Files", "type": "Local FS", "appGroup": "Local Storage",
              "scope": "personal", "orgId": self.org_id, "isActive": True, **now}], CollectionNames.APPS.value)

    def entry(self, path: str, *, revision: str = "1", is_file: bool = True) -> FileRecord:
        parent = path.rpartition("/")[0] or None
        return FileRecord(
            org_id=self.org_id, record_name=path.rpartition("/")[2], record_type=RecordType.FILE, external_record_id=path,
            external_revision_id=revision, version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.LOCAL_FS,
            connector_id=self.connector_id, record_group_type=RecordGroupType.DRIVE, external_record_group_id=self.connector_id,
            parent_external_record_id=parent, parent_record_type=RecordType.FILE if parent else None, path=path,
            is_file=is_file, size_in_bytes=3, mime_type="text/plain" if is_file else "text/directory",
        )

    async def stored(self, path: str) -> dict | None:
        rows = await self.graph.http_client.execute_aql(
            f"FOR r IN {RECORDS} FILTER r.connectorId == @c AND r.externalRecordId == @e RETURN r", {"c": self.connector_id, "e": path})
        assert len(rows) <= 1, f"{path} is stored {len(rows)} times"
        return rows[0] if rows else None

    async def parents(self, key: str) -> list[str]:
        return await self.graph.http_client.execute_aql(
            f"FOR e IN {RELATIONS} FILTER e._to == @id AND e.relationshipType == 'PARENT_CHILD' RETURN DOCUMENT(e._from).externalRecordId",
            {"id": f"{RECORDS}/{key}"})

    def index_the_next_record(self, monkeypatch: pytest.MonkeyPatch, keys: list[str]) -> list[str]:
        """While a transaction that wrote one of ``keys`` is open, indexing finishes the next one. Returns what it wrote."""
        upsert, indexed = self.graph.batch_upsert_records, []

        async def meanwhile(records: list[FileRecord], *args: object, **kwargs: object) -> object:
            result = await upsert(records, *args, **kwargs)
            at = keys.index(records[0].id) if records[0].id in keys else len(keys)
            if at + 1 < len(keys):
                indexed.append(keys[at + 1])
                assert await self.graph.update_node(keys[at + 1], RECORDS, {"extractionStatus": "COMPLETED"})
            return result

        monkeypatch.setattr(self.graph, "batch_upsert_records", meanwhile)
        return indexed

    def note_vector_work(self, monkeypatch: pytest.MonkeyPatch, keys: list[str]) -> list[int]:
        """Each time a transaction writes a second one of ``keys``, indexing writes the connector's document. So a transaction of
        two or more records always loses the counter, and one of a single record never does. Returns one entry for each
        transaction that met such a write."""
        begin, upsert, met = self.graph.begin_transaction, self.graph.batch_upsert_records, []
        wrote: set[str] = set()

        async def begun(*args: object, **kwargs: object) -> object:
            wrote.clear()
            return await begin(*args, **kwargs)

        async def meanwhile(records: list[FileRecord], *args: object, **kwargs: object) -> object:
            result = await upsert(records, *args, **kwargs)
            first_alone = len(wrote) < 2
            wrote.update(r.id for r in records if r.id in keys)
            if first_alone and len(wrote) >= 2:
                met.append(len(wrote))
                assert await self.graph.update_node(self.connector_id, CollectionNames.APPS.value, {"scopeProjectionOpened": len(met)})
            return result

        monkeypatch.setattr(self.graph, "begin_transaction", begun)
        monkeypatch.setattr(self.graph, "batch_upsert_records", meanwhile)
        return met

    async def drop(self) -> None:
        for collection in (RECORDS, CollectionNames.RECORD_GROUPS.value):
            keys = await self.graph.http_client.execute_aql(f"FOR d IN {collection} FILTER d.connectorId == @c RETURN d._key",
                                                            {"c": self.connector_id})
            await self.graph.delete_nodes_and_edges(keys, collection)
        await self.graph.delete_nodes_and_edges([self.connector_id], CollectionNames.APPS.value)
        await self.graph.delete_nodes_and_edges([self.org_id], CollectionNames.ORGS.value)


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    try:
        graph = await connect_arango(logger, "batch_under_indexing_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    # Only the waits between tries: which tries there are, and how many, stays the product's.
    monkeypatch.setattr(graph_data_store, "_RETRY_BASE_DELAY", 0.01)
    w = _World(graph)
    try:
        await w.create()
        yield w
    finally:
        monkeypatch.undo()
        await w.drop()
        await graph.disconnect()


async def _saved_folder(w: _World) -> list[FileRecord]:
    files = [w.entry(f"old/doc-{i}.txt") for i in range(FILES)]
    await w.processor.on_new_records([(w.entry("old", is_file=False), []), *((f, []) for f in files)])
    await w.processor.on_new_records([(w.entry("new", is_file=False), [])])
    w.events.clear()
    return files


async def test_a_folder_moved_while_its_files_are_indexed_is_moved_whole(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    files = await _saved_folder(world)
    indexed = world.index_the_next_record(monkeypatch, [f.id for f in files])

    await world.processor.on_records_moved(
        [(f"old/doc-{i}.txt", world.entry(f"new/doc-{i}.txt"), []) for i in range(FILES)], permissions_fetched=True)

    assert set(indexed) == {f.id for f in files[1:]}, "indexing wrote each later file during the move"
    for i, before in enumerate(files):
        moved = await world.stored(f"new/doc-{i}.txt")
        assert moved is not None and moved["_key"] == before.id, f"doc-{i} did not keep its record"
        assert await world.stored(f"old/doc-{i}.txt") is None
        assert await world.parents(before.id) == ["new"]
        assert moved["extractionStatus"] == ("COMPLETED" if i else before.extraction_status), "what indexing wrote was lost"
    assert [kind["eventType"] for _, kind in world.events if kind["eventType"] in ("newRecord", "updateRecord", "deleteRecord")] == []


async def test_a_batch_saved_while_its_records_are_indexed_is_saved_whole(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    files = await _saved_folder(world)
    indexed = world.index_the_next_record(monkeypatch, [f.id for f in files])

    saved = await world.processor.on_new_records([(world.entry(f"old/doc-{i}.txt", revision="2"), []) for i in range(FILES)])

    assert set(indexed) == {f.id for f in files[1:]}
    assert [r.id for r in saved] == [f.id for f in files]
    for i, before in enumerate(files):
        stored = await world.stored(f"old/doc-{i}.txt")
        assert (stored["_key"], stored["externalRevisionId"], stored["version"]) == (before.id, "2", 1)
    assert [key for key, message in world.events if message["eventType"] == "newRecord"] == [f.id for f in files], "one event per file"


async def test_a_folder_moved_while_indexing_writes_the_connectors_document_is_moved_whole(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = await _saved_folder(world)
    before_generation = (await world.graph.get_document(world.connector_id, CollectionNames.APPS.value)).get(GENERATION_KEY) or 0
    met = world.note_vector_work(monkeypatch, [f.id for f in files])

    await world.processor.on_records_moved(
        [(f"old/doc-{i}.txt", world.entry(f"new/doc-{i}.txt"), []) for i in range(FILES)], permissions_fetched=True)

    assert len(met) == 3, "7, 4 and 2 records at a time lost the counter; one by one they went through"
    for i, before in enumerate(files):
        moved = await world.stored(f"new/doc-{i}.txt")
        assert moved is not None and moved["_key"] == before.id, f"doc-{i} did not keep its record"
        assert await world.stored(f"old/doc-{i}.txt") is None and await world.parents(before.id) == ["new"]
    app = await world.graph.get_document(world.connector_id, CollectionNames.APPS.value)
    assert app[GENERATION_KEY] >= before_generation + FILES, "each committed move moved the counter"
    assert app["scopeProjectionOpened"] == len(met), "what indexing wrote was lost"
