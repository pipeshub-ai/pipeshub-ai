"""A record read before its file was replaced does not write the old content fields back: one set of cases for every
graph store.

Through the real ``DataSourceEntitiesProcessor``: a rename, a move or a save reads the record, the file is replaced
(and perhaps indexed) meanwhile, and only then is it saved. A module that runs them gives ``graph`` (the store's
provider), ``org_id`` (bound, where the store needs it) and ``write_conflict`` (makes the error the store raises for
a write it wants run again): ``test_stale_record_writes_real_backends.py`` and
``postgres/test_stale_record_writes_pg.py``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models.entities import STORED_CONTENT_FIELDS, FileRecord, RecordType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger("stale-record-writes-it")
RECORDS = CollectionNames.RECORDS.value


async def world(graph: object, org_id: str) -> tuple[DataSourceEntitiesProcessor, str]:
    """One uploaded file, ``a.txt``, saved through the processor."""
    run = uuid.uuid4().hex[:10]
    kb_id, now = f"kb-{run}", get_epoch_timestamp_in_ms()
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
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    processor, record_id = await world(graph, org_id)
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
    graph: object, org_id: str, write: object, checksum: str | None,
) -> None:
    processor, record_id = await world(graph, org_id)
    stale = await graph.get_file_record_by_id(record_id)
    assert stale.md5_hash == "old"
    # What a replace, and then indexing, leave on the record meanwhile.
    assert await graph.update_node(
        record_id, RECORDS, {"md5Checksum": checksum, "sizeInBytes": 9, "externalRevisionId": "2"}
    )

    await write(processor, stale)

    stored = await graph.get_document(record_id, RECORDS)
    assert (stored.get("md5Checksum"), stored["sizeInBytes"], stored["externalRevisionId"]) == (checksum, 9, "2")


def _break_the_save(
    graph: object, monkeypatch: pytest.MonkeyPatch, step: str, error: Callable[[], Exception], times: int,
) -> list[str]:
    """Make the first read, the lock write or the second read of a save raise ``error``, at most ``times`` times."""
    read, lock = graph.get_nodes_by_field_in, graph.batch_update_nodes
    reads, raised = [], []

    def fail() -> None:
        if len(raised) < times:
            raised.append(step)
            raise error()

    async def failing_read(collection: str, field: str, values: list, *args: object, **kwargs: object) -> object:
        if list(kwargs.get("return_fields") or []) == list(STORED_CONTENT_FIELDS):
            reads.append(None)
            if step == "read" or (step == "reread" and len(reads) % 2 == 0):
                fail()
        return await read(collection, field, values, *args, **kwargs)

    async def failing_lock(nodes: list, collection: str, *args: object, **kwargs: object) -> object:
        if step == "lock" and collection == RECORDS and nodes and set(nodes[0]) == {"id", "orgId"}:
            fail()
        return await lock(nodes, collection, *args, **kwargs)

    monkeypatch.setattr(graph, "get_nodes_by_field_in", failing_read)
    monkeypatch.setattr(graph, "batch_update_nodes", failing_lock)
    return raised


def _events(processor: DataSourceEntitiesProcessor) -> list[str]:
    return [
        message["eventType"]
        for call in processor.messaging_producer.send_messages.call_args_list
        if call.args[0] != "record-title-events"
        for _, message in call.args[1]
    ]


async def _changed_since_stored(graph: object, processor: DataSourceEntitiesProcessor, record_id: str) -> FileRecord:
    """The record as its source now has it, to be saved."""
    record = await graph.get_file_record_by_id(record_id)
    record.external_revision_id, record.md5_hash = "2", None
    processor.messaging_producer.send_messages.reset_mock()
    return record


class _StoreFailed(Exception):
    pass


@pytest.mark.parametrize("step", ["read", "lock", "reread"])
async def test_a_save_that_cannot_keep_the_stored_content_fails_and_writes_nothing(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    processor, record_id = await world(graph, org_id)
    changed = await _changed_since_stored(graph, processor, record_id)
    before = await graph.get_document(record_id, RECORDS)
    raised = _break_the_save(graph, monkeypatch, step, _StoreFailed, times=99)

    with pytest.raises(_StoreFailed):
        await _sync_save(processor, changed)

    assert raised
    assert await graph.get_document(record_id, RECORDS) == before
    assert _events(processor) == []


@pytest.mark.parametrize(
    ("write", "events"), [(_rename, 0), (_move, 1), (_save, 0), (_sync_save, 1)],
    ids=["rename", "move", "save", "sync-save"],
)
async def test_a_save_that_loses_a_write_conflict_is_run_again(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, write_conflict: Callable[[], Exception],
    write: Callable[..., Awaitable[None]], events: int,
) -> None:
    processor, record_id = await world(graph, org_id)
    changed = await _changed_since_stored(graph, processor, record_id)
    raised = _break_the_save(graph, monkeypatch, "lock", write_conflict, times=1)

    await write(processor, changed)

    assert raised
    assert (await graph.get_document(record_id, RECORDS))["externalRevisionId"] == "2"
    assert len(_events(processor)) == events


async def test_a_save_takes_nothing_from_the_row_of_another_org(graph: object, org_id: str) -> None:
    processor, record_id = await world(graph, org_id)
    record = await graph.get_file_record_by_id(record_id)
    theirs = {"md5Checksum": "f" * 32, "storageDocumentId": "5" * 24, "externalRevisionId": "theirs", "sizeInBytes": 99}
    assert await graph.update_node(record_id, RECORDS, theirs)
    before = await graph.get_document(record_id, RECORDS)
    record.org_id = uuid.uuid4().hex[:24]          # the row is not of the org this record claims

    async with processor.data_store_provider.transaction() as tx_store:
        await tx_store._keep_content_stored_since([record])

    assert (record.md5_hash, record.storage_document_id, record.external_revision_id, record.size_in_bytes) == (
        "old", None, "1", 3,
    )
    assert await graph.get_document(record_id, RECORDS) == before
