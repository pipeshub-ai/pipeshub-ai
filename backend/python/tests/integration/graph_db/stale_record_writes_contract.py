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
import contextlib
import contextvars
import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.storage_cleanup import (
    StorageCleanupHelper,
)
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    GraphTransactionStore,
    retry_on_deadlock,
)
from app.core.org_context import (
    MissingOrgContext,
    OrgContext,
    OrgMismatch,
    bind_optional,
)
from app.models.entities import (
    STORED_CONTENT_FIELDS,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.attr_rev import STORE_SET_FIELDS
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger("stale-record-writes-it")
RECORDS = CollectionNames.RECORDS.value


async def world(
    graph: object, org_id: str, origin: OriginTypes = OriginTypes.UPLOAD,
) -> tuple[DataSourceEntitiesProcessor, str]:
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
    producer.send_message = AsyncMock(return_value=True)
    processor.messaging_producer = producer
    record = FileRecord(
        org_id=org_id, record_name="a.txt", record_type=RecordType.FILE, external_record_id=f"doc-{run}",
        external_revision_id="1", version=0, origin=origin, connector_name=Connectors.KNOWLEDGE_BASE,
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
        # Neo4j and PostgreSQL make the other writer wait for the commit. ArangoDB lets it commit and refuses ours.
        if not type(graph).__name__.startswith("Arango"):
            assert not done or other.exception() is not None or other.result() is not True
        return await upsert(*args, **kwargs)

    monkeypatch.setattr(graph, "batch_upsert_records", meanwhile)
    try:
        async with processor.data_store_provider.transaction() as tx_store:
            await tx_store.batch_upsert_records([stale])
    except Exception as error:
        assert graph.is_write_conflict(error), error
    results = await asyncio.gather(*others, return_exceptions=True)

    # On every store: a change that was accepted is still there.
    if results[0] is True:
        assert (await graph.get_document(record_id, RECORDS))["md5Checksum"] == "meanwhile"
    else:
        assert not type(graph).__name__.startswith("Arango"), results


async def test_the_row_lock_writes_nothing_and_takes_only_the_rows_of_the_org_given(graph: object, org_id: str) -> None:
    """``lock_records``: a record given for another org, or not stored, is neither locked nor created; a locked one is
    left as it was, and another writer of it waits for the commit or is refused."""
    processor, record_id = await world(graph, org_id)
    other, missing = uuid.uuid4().hex[:24], uuid.uuid4().hex

    async def state() -> dict:
        document = await graph.get_document(record_id, RECORDS)
        return {key: value for key, value in document.items() if key not in ("_rev", "md5Checksum", *STORE_SET_FIELDS)}

    def write(value: str) -> asyncio.Task:
        return asyncio.create_task(graph.update_node(record_id, RECORDS, {"md5Checksum": value}))

    before = await state()
    async with processor.data_store_provider.transaction(explicit=True) as tx_store:
        await graph.lock_records({record_id: other, missing: org_id}, transaction=tx_store.txn)
        assert await asyncio.wait_for(write("not-locked"), 10) is True
    assert await graph.get_document(missing, RECORDS) is None

    refused_to_us = False
    try:
        async with processor.data_store_provider.transaction(explicit=True) as tx_store:
            await graph.lock_records({record_id: org_id}, transaction=tx_store.txn)
            writer = write("after-the-lock")
            done, _ = await asyncio.wait({writer}, timeout=2)
    except Exception as error:
        assert graph.is_write_conflict(error), error
        refused_to_us = True
    result = (await asyncio.gather(writer, return_exceptions=True))[0]
    assert refused_to_us or not done or result is not True, "the record was not locked"

    assert await state() == before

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
    read, lock = graph.get_records_by_record_ids, graph.lock_records
    reads, raised = [], []

    def fail() -> None:
        if len(raised) < times:
            raised.append(step)
            raise error()

    content_fields = [name for name in STORED_CONTENT_FIELDS if name != "_key"]

    async def failing_read(ids: list, org_id: str, *args: object, **kwargs: object) -> object:
        if list(kwargs.get("fields") or []) == content_fields:
            reads.append(None)
            if step == "read" or (step == "reread" and len(reads) % 2 == 0):
                fail()
        return await read(ids, org_id, *args, **kwargs)

    async def failing_lock(orgs: dict, *args: object, **kwargs: object) -> object:
        if step == "lock":
            fail()
        return await lock(orgs, *args, **kwargs)

    monkeypatch.setattr(graph, "get_records_by_record_ids", failing_read)
    monkeypatch.setattr(graph, "lock_records", failing_lock)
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


@pytest.mark.parametrize("bound", ["record-org", "row-org", "no-context"])
@pytest.mark.parametrize("entry", ["before-the-read", "before-the-write"])
async def test_a_save_takes_nothing_from_the_row_of_another_org(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, entry: str, bound: str,
) -> None:
    """The row is stored for ``org_id``; the record names the same id and claims another org. Whatever context the
    save runs in (a request of either org, or a job that bound none), the row is not read into it, locked or written."""
    processor, record_id = await world(graph, org_id)
    record = await graph.get_file_record_by_id(record_id)
    theirs = {"md5Checksum": "f" * 32, "storageDocumentId": "5" * 24, "externalRevisionId": "theirs", "sizeInBytes": 99}
    assert await graph.update_node(record_id, RECORDS, theirs)
    before = await graph.get_document(record_id, RECORDS)
    record.org_id = claimed = uuid.uuid4().hex[:24]
    writes = AsyncMock(wraps=graph.lock_records)
    monkeypatch.setattr(graph, "lock_records", writes)
    context = {
        "record-org": OrgContext(claimed, None, "job", "job:test", "t"),
        "row-org": OrgContext(org_id, None, "job", "job:test", "t"),
        "no-context": None,
    }[bound]
    # A store that reads the ambient org refuses to work without one; nothing is read or written then either.
    refuses = context is None and type(graph).__name__.startswith("Postgres")

    async def save() -> None:
        with bind_optional(context):
            async with processor.data_store_provider.transaction() as tx_store:
                if entry == "before-the-read":
                    await tx_store.lock_stored_records([record], claimed)
                else:
                    await tx_store._keep_content_stored_since([record])

    # In a context of its own: the test's holds an org, and one org cannot be bound inside another's.
    with pytest.raises(MissingOrgContext) if refuses else contextlib.nullcontext():
        await asyncio.create_task(save(), context=contextvars.Context())

    assert (record.md5_hash, record.storage_document_id, record.external_revision_id, record.size_in_bytes) == (
        "old", None, "1", 3,
    )
    writes.assert_not_awaited()
    assert await graph.get_document(record_id, RECORDS) == before


_REPLACED = {
    "md5Checksum": None, "sizeInBytes": 9, "externalRevisionId": "2", "storageDocumentId": "6" * 24,
    "indexingStatus": ProgressStatus.IN_PROGRESS.value,     # indexing has taken the new content up
}
# A connector's object says what the source has: what changes under it is what indexing stores.
_INDEXED = {
    "md5Checksum": "new", "sizeInBytes": 9, "storageDocumentId": "6" * 24,
    "indexingStatus": ProgressStatus.COMPLETED.value,
}


def _write_after_the_first_read(graph: object, monkeypatch: pytest.MonkeyPatch, ids: list[str], values: dict) -> list:
    """Right after a transaction first reads stored records, another writer commits ``values`` on ``ids``."""
    written: list = []

    def after(name: str) -> None:
        read = getattr(graph, name)

        async def then_write(*args: object, **kwargs: object) -> object:
            found = await read(*args, **kwargs)
            if found and kwargs.get("transaction") and not written:
                written.append(name)
                for record_id in ids:
                    assert await graph.update_node(record_id, RECORDS, dict(values))
            return found

        monkeypatch.setattr(graph, name, then_write)

    after("get_record_by_external_id")
    after("get_records_by_connector_external_ids")
    return written


async def _backfill(processor: DataSourceEntitiesProcessor, stale: list[FileRecord]) -> None:
    for record in stale:
        record.source_updated_at = 1_700_000_000_000
        await processor.on_record_metadata_update(record)


async def _renames_each(processor: DataSourceEntitiesProcessor, stale: list[FileRecord]) -> None:
    for record in stale:
        await _rename(processor, record)


async def _moves(processor: DataSourceEntitiesProcessor, stale: list[FileRecord]) -> None:
    await processor.on_records_moved([(r.external_record_id, r, []) for r in stale])


async def _sync_saves(processor: DataSourceEntitiesProcessor, stale: list[FileRecord]) -> None:
    await processor.on_new_records([(r, []) for r in stale])


@pytest.mark.parametrize(
    ("write", "count"), [(_renames_each, 1), (_backfill, 1), (_moves, 1), (_moves, 2), (_sync_saves, 2)],
    ids=["rename", "timestamp-backfill", "move", "batch-move", "batch-sync-save"],
)
@pytest.mark.parametrize("record", ["read-earlier", "connector-object"])
async def test_a_write_committed_after_the_first_read_of_a_save_is_kept(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, write: Callable[..., Awaitable[None]], count: int,
    record: str,
) -> None:
    origin = OriginTypes.UPLOAD if record == "read-earlier" else OriginTypes.CONNECTOR
    processor, first = await world(graph, org_id, origin)
    record_ids = [first]
    if count > 1:
        one = await graph.get_file_record_by_id(first)
        other = one.model_copy(update={
            "id": uuid.uuid4().hex, "external_record_id": f"{one.external_record_id}-2", "record_name": "two.txt",
            "md5_hash": "old", "read_content": None,
        })
        await processor.on_new_records([(other, [])])
        record_ids.append(other.id)
    for record_id in record_ids:
        assert await graph.update_node(record_id, RECORDS, {
            "md5Checksum": "old", "storageDocumentId": "5" * 24, "indexingStatus": ProgressStatus.COMPLETED.value,
        })
    stale = [await graph.get_file_record_by_id(record_id) for record_id in record_ids]
    if record == "connector-object":
        stale = [
            FileRecord(
                org_id=r.org_id, record_name=r.record_name, record_type=r.record_type,
                external_record_id=r.external_record_id, external_revision_id=r.external_revision_id, version=0,
                origin=r.origin, connector_name=r.connector_name, connector_id=r.connector_id, is_file=True,
            )
            for r in stale
        ]
    meanwhile = _REPLACED if record == "read-earlier" else _INDEXED
    # The last of a batch, so that what was read for it is older than its turn.
    written = _write_after_the_first_read(graph, monkeypatch, record_ids[-1:], meanwhile)

    await write(processor, stale)

    assert written
    stored = await graph.get_document(record_ids[-1], RECORDS)
    kept = {key: stored.get(key) for key in meanwhile}
    assert kept == meanwhile, (written, kept)


async def _two_files(graph: object, processor: DataSourceEntitiesProcessor, first_id: str) -> list[FileRecord]:
    """The world's file and one more, in the order of their ids."""
    one = await graph.get_file_record_by_id(first_id)
    other = one.model_copy(update={
        "id": uuid.uuid4().hex, "external_record_id": f"{one.external_record_id}-2", "record_name": "two.txt",
        "md5_hash": "old", "read_content": None,
    })
    await processor.on_new_records([(other, [])])
    return sorted([await graph.get_file_record_by_id(i) for i in (first_id, other.id)], key=lambda r: r.id)


async def _sync_batch(processor: DataSourceEntitiesProcessor, records: list[FileRecord]) -> None:
    for record in records:
        record.md5_hash, record.external_revision_id = "new", "2"
    await processor.on_new_records([(record, []) for record in records])


def _hold_after_the_first_lock(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """(set when a save holds its row locks, to set for it to go on)."""
    holds, go = asyncio.Event(), asyncio.Event()
    lock = GraphTransactionStore.lock_stored_records

    async def held(self: GraphTransactionStore, *args: object, **kwargs: object) -> None:
        await lock(self, *args, **kwargs)
        if not holds.is_set():
            holds.set()
            await go.wait()

    monkeypatch.setattr(GraphTransactionStore, "lock_stored_records", held)
    return holds, go


async def test_a_batch_that_meets_a_writer_holding_its_rows_in_the_other_order_keeps_its_write(
    graph: object, org_id: str,
) -> None:
    processor, first_id = await world(graph, org_id)
    low, high = await _two_files(graph, processor, first_id)
    refused: list[Exception] = []
    try:
        async with processor.data_store_provider.transaction(explicit=True) as other:
            await other.batch_update_nodes([{"id": high.id, "orgId": org_id}], RECORDS)
            save = asyncio.create_task(_sync_batch(processor, [high, low]))
            # Long enough for the save to take the first row and wait for the second.
            await asyncio.sleep(0.5)
            await other.batch_update_nodes([{"id": low.id, "orgId": org_id}], RECORDS)
    except Exception as e:  # -- a store that sees the deadlock may pick this writer to lose
        refused.append(e)

    await asyncio.wait_for(save, timeout=120)

    for record_id in (low.id, high.id):
        stored = await graph.get_document(record_id, RECORDS)
        assert stored["md5Checksum"] == "new", (refused, stored)


@pytest.mark.parametrize("first", ["save", "delete"])
async def test_a_batch_and_a_delete_of_its_records_at_once_both_finish(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, first: str,
) -> None:
    processor, first_id = await world(graph, org_id)
    records = await _two_files(graph, processor, first_id)
    ids, connector_id = [r.id for r in records], records[0].connector_id

    def delete() -> Awaitable[dict]:
        return processor.on_records_deleted_cascade(ids[::-1], connector_id, soft_delete=False)

    if first == "save":
        holds, go = _hold_after_the_first_lock(monkeypatch)
        save = asyncio.create_task(_sync_batch(processor, records))
        await asyncio.wait_for(holds.wait(), timeout=60)
        removal = asyncio.create_task(delete())
    else:
        holds, go = asyncio.Event(), asyncio.Event()
        remove = GraphTransactionStore.delete_records_recursive

        async def held(self: GraphTransactionStore, *args: object, **kwargs: object) -> dict:
            result = await remove(self, *args, **kwargs)
            if not holds.is_set():
                holds.set()
                await go.wait()
            return result

        monkeypatch.setattr(GraphTransactionStore, "delete_records_recursive", held)
        removal = asyncio.create_task(delete())
        await asyncio.wait_for(holds.wait(), timeout=60)
        save = asyncio.create_task(_sync_batch(processor, records))
    # Long enough for the second to reach the rows the first holds.
    await asyncio.sleep(1)
    go.set()
    _, removed = await asyncio.wait_for(asyncio.gather(save, removal), timeout=120)

    assert removed["success"], removed
    stored = [await graph.get_record_by_external_id(connector_id, r.external_record_id) for r in records]
    # Either order is right: a store that breaks a deadlock reruns the loser, so which one ran last is its choice.
    # Never half of the batch, and never the content of before the save.
    assert [r.md5_hash for r in stored if r] in ([], ["new", "new"]), (removed, stored)
    if first == "delete":
        assert all(stored), "the source still has them: the save makes them again"


async def test_no_call_to_storage_or_the_broker_is_made_while_a_move_holds_its_row_locks(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    processor, record_id = await world(graph, org_id)
    assert await graph.update_node(record_id, RECORDS, {"virtualRecordId": uuid.uuid4().hex})
    held: list[bool] = [False]
    calls: list[tuple[str, bool]] = []
    lock, commit = GraphTransactionStore.lock_stored_records, graph.commit_transaction

    async def locking(self: GraphTransactionStore, *args: object, **kwargs: object) -> None:
        held[0] = True
        await lock(self, *args, **kwargs)

    async def committing(*args: object, **kwargs: object) -> object:
        result = await commit(*args, **kwargs)
        held[0] = False
        return result

    async def storage(self: StorageCleanupHelper, *args: object, **kwargs: object) -> None:
        calls.append(("storage", held[0]))

    async def send(topic: str, messages: list) -> list[bool]:
        calls.append(("broker", held[0]))
        return [True] * len(messages)

    monkeypatch.setattr(GraphTransactionStore, "lock_stored_records", locking)
    monkeypatch.setattr(graph, "commit_transaction", committing)
    monkeypatch.setattr(StorageCleanupHelper, "move_record_tree", storage)

    # A path that follows the name, so that the rename below owes a move of the stored files.
    async def path(self: StorageCleanupHelper, record: FileRecord, transaction: str | None = None) -> str:
        return f"records/{record.record_name}"

    monkeypatch.setattr(StorageCleanupHelper, "build_record_path", path)
    processor.messaging_producer.send_messages = AsyncMock(side_effect=send)
    stale = await graph.get_file_record_by_id(record_id)
    stale.record_name, stale.external_revision_id = "b.txt", "2"

    await processor.on_records_moved([(stale.external_record_id, stale, [])])

    assert {kind for kind, _ in calls} >= {"storage"}, calls
    assert not [kind for kind, locked in calls if locked and kind == "storage"], calls
    # The one broker call that may share the transaction is a store's own outbox, written with the rows.
    if not getattr(graph, "transaction_sees_later_commits", False):
        assert not [kind for kind, locked in calls if locked], calls


async def test_a_record_in_the_trash_that_is_sent_again_under_a_new_id_is_locked(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    processor, record_id = await world(graph, org_id)
    record = await graph.get_file_record_by_id(record_id)
    assert await graph.update_node(record_id, RECORDS, {"isDeleted": True})
    writes = AsyncMock(wraps=graph.lock_records)
    monkeypatch.setattr(graph, "lock_records", writes)
    again = record.model_copy(update={"id": uuid.uuid4().hex, "read_content": None})

    async with processor.data_store_provider.transaction() as tx_store:
        await tx_store.lock_stored_records([again], org_id)

    assert [key for call in writes.await_args_list for key in call.args[0]] == [record_id]


def _updates(processor: DataSourceEntitiesProcessor) -> int:
    return [*_events(processor), *_all_events(processor)].count("updateRecord")


async def _content_update(processor: DataSourceEntitiesProcessor, record: FileRecord) -> None:
    """A replacement, which is sent to be indexed exactly once, also when its transaction is run again."""
    before = _updates(processor)
    await processor.on_record_content_update(record)
    assert _updates(processor) - before == 1, (_events(processor), _all_events(processor))


@pytest.mark.parametrize(
    "write", [_rename, _move, _sync_save, _content_update], ids=["rename", "move", "sync-save", "content-update"],
)
async def test_a_save_run_again_takes_what_is_stored_then_not_what_its_first_try_took(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, write_conflict: Callable[[], Exception],
    write: Callable[..., Awaitable[None]],
) -> None:
    processor, record_id = await world(graph, org_id, OriginTypes.CONNECTOR)
    old = {"md5Checksum": "old", "storageDocumentId": "5" * 24, "sizeInBytes": 3, "version": 1}
    newer = {"md5Checksum": "new", "storageDocumentId": "6" * 24, "sizeInBytes": 9, "version": 5}
    assert await graph.update_node(record_id, RECORDS, old)
    stored = await graph.get_file_record_by_id(record_id)
    # The connector's own object: what the source says, and no checksum, size, stored document or version.
    record = FileRecord(
        org_id=org_id, record_name="b.txt", record_type=stored.record_type, external_record_id=stored.external_record_id,
        external_revision_id=stored.external_revision_id, version=0, origin=stored.origin,
        connector_name=stored.connector_name, connector_id=stored.connector_id, is_file=True,
    )
    upsert, rollback = graph.batch_upsert_records, graph.rollback_transaction
    failed: list[bool] = []
    written: list[bool] = []

    async def lose_once(*args: object, **kwargs: object) -> object:
        if not failed:
            failed.append(True)
            raise write_conflict()
        return await upsert(*args, **kwargs)

    async def then_another_writes(*args: object, **kwargs: object) -> object:
        result = await rollback(*args, **kwargs)
        if failed and not written:
            written.append(True)
            assert await graph.update_node(record_id, RECORDS, newer)
        return result

    monkeypatch.setattr(graph, "batch_upsert_records", lose_once)
    monkeypatch.setattr(graph, "rollback_transaction", then_another_writes)

    await write(processor, record)

    assert written
    document = await graph.get_document(record_id, RECORDS)
    assert {key: document.get(key) for key in newer} == newer, document


_DATE = 1_600_000_000_000


async def _renames(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    read.record_name = "renamed.txt"
    await processor.on_record_metadata_update(read)


async def _move_into(processor: DataSourceEntitiesProcessor, read: FileRecord, name: str) -> None:
    """A move in a knowledge base names a stored folder by its record id: store the folder, then point at it."""
    folder_id = f"{name}-{read.org_id}"
    folder = FileRecord(
        id=folder_id, org_id=read.org_id, record_name=name, record_type=RecordType.FILE, external_record_id=folder_id,
        external_revision_id="1", version=0, origin=read.origin, connector_name=read.connector_name,
        connector_id=read.connector_id, is_file=False,
    )
    await processor.on_new_records([(folder, [])])
    read.parent_external_record_id = folder_id


async def _moves_to_a_folder(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    await _move_into(processor, read, "folder")
    await processor.on_records_moved([(read.external_record_id, read, [])])


async def _replaces(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    read.source_created_at, read.source_updated_at, read.external_revision_id = _DATE, _DATE, "replaced"
    read.content_replaced()
    read.size_in_bytes = 9
    await _content_update(processor, read)


def _in_org(expected: dict, org_id: str) -> dict:
    """The folder a move names is stored under an id of its organisation."""
    if "externalParentId" not in expected:
        return expected
    return {**expected, "externalParentId": f"{expected['externalParentId']}-{org_id}"}


_STORES = {
    _renames: {"recordName": "renamed.txt"},
    _moves_to_a_folder: {"externalParentId": "folder"},
    _replaces: {
        "sourceCreatedAtTimestamp": _DATE, "sourceLastModifiedTimestamp": _DATE, "externalRevisionId": "replaced",
        "sizeInBytes": 9,
    },
}


@pytest.mark.parametrize(
    ("first", "meanwhile"),
    [(_renames, _replaces), (_renames, _moves_to_a_folder), (_moves_to_a_folder, _renames), (_replaces, _renames),
     (_replaces, _moves_to_a_folder)],
    ids=["rename-replace", "rename-move", "move-rename", "replace-rename", "replace-move"],
)
async def test_two_changes_made_from_the_same_read_are_both_kept(
    graph: object, org_id: str, first: Callable[..., Awaitable[None]], meanwhile: Callable[..., Awaitable[None]],
) -> None:
    processor, record_id = await world(graph, org_id)
    read, theirs = [await graph.get_file_record_by_id(record_id) for _ in range(2)]

    await meanwhile(processor, theirs)
    await first(processor, read)

    expected = _in_org({**_STORES[first], **_STORES[meanwhile]}, org_id)
    document = await graph.get_document(record_id, RECORDS)
    assert {key: document.get(key) for key in expected} == expected, document


async def _renames_again(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    read.record_name = "again.txt"
    await processor.on_record_metadata_update(read)


async def _moves_again(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    await _move_into(processor, read, "other-folder")
    await processor.on_records_moved([(read.external_record_id, read, [])])


async def _replaces_again(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    read.source_created_at, read.source_updated_at, read.external_revision_id = _DATE + 1, _DATE + 1, "again"
    read.content_replaced()
    read.size_in_bytes = 11
    await _content_update(processor, read)


@pytest.mark.parametrize(
    ("first", "later", "expected"),
    [
        (_renames, _renames_again, {"recordName": "again.txt"}),
        (_moves_to_a_folder, _moves_again, {"externalParentId": "other-folder"}),
        (_replaces, _replaces_again,
         {"externalRevisionId": "again", "sizeInBytes": 11, "sourceLastModifiedTimestamp": _DATE + 1}),
    ],
    ids=["rename", "move", "replace"],
)
async def test_the_later_of_two_changes_to_the_same_thing_is_written(
    graph: object, org_id: str, first: Callable[..., Awaitable[None]], later: Callable[..., Awaitable[None]],
    expected: dict,
) -> None:
    processor, record_id = await world(graph, org_id)
    read, theirs = [await graph.get_file_record_by_id(record_id) for _ in range(2)]

    await first(processor, theirs)
    await later(processor, read)

    expected = _in_org(expected, org_id)
    document = await graph.get_document(record_id, RECORDS)
    assert {key: document.get(key) for key in expected} == expected, document


async def _indexed_file(graph: object, org_id: str) -> tuple[DataSourceEntitiesProcessor, str]:
    """A file from a source, indexed at revision ``1`` with checksum ``old``."""
    processor, record_id = await world(graph, org_id, OriginTypes.CONNECTOR)
    assert await graph.batch_update_nodes(
        [{"id": record_id, "orgId": org_id, "indexingStatus": ProgressStatus.COMPLETED.value, "md5Checksum": "old",
          "externalRevisionId": "1"}],
        RECORDS,
    )
    processor.messaging_producer.send_messages.reset_mock()
    processor.messaging_producer.send_message = AsyncMock(return_value=True)
    return processor, record_id


async def _as_the_source_has_it(graph: object, record_id: str, **values: object) -> FileRecord:
    """A connector's own object: built from the source, not read back from the store."""
    record = await graph.get_file_record_by_id(record_id)
    record.read_content = None
    for name, value in values.items():
        setattr(record, name, value)
    return record


def _all_events(processor: DataSourceEntitiesProcessor) -> list[str]:
    return _events(processor) + [
        call.args[1]["eventType"] for call in processor.messaging_producer.send_message.call_args_list
        if call.args[0] != "record-title-events"
    ]


_EDITED = {"external_revision_id": "2", "md5_hash": "new", "record_name": "renamed.txt"}
_STORED = ("indexingStatus", "md5Checksum", "externalRevisionId", "recordName")


async def _stored_values(graph: object, record_id: str) -> tuple:
    document = await graph.get_document(record_id, RECORDS)
    return tuple(document.get(key) for key in _STORED)


async def test_a_metadata_save_does_not_name_content_that_was_not_indexed(graph: object, org_id: str) -> None:
    processor, record_id = await _indexed_file(graph, org_id)

    await processor.on_record_metadata_update(await _as_the_source_has_it(graph, record_id, **_EDITED))

    # Nothing else runs: the next sync still sees the old revision, so it sends the change again.
    assert await _stored_values(graph, record_id) == ("COMPLETED", "old", "1", "renamed.txt")
    assert _all_events(processor) == []

    await processor.on_record_content_update(await _as_the_source_has_it(graph, record_id, **_EDITED))

    status, *identity = await _stored_values(graph, record_id)
    assert (status, identity) == ("QUEUED", ["new", "2", "renamed.txt"])
    assert _all_events(processor) == ["updateRecord"]


@pytest.mark.parametrize("checksum", [None, "old"], ids=["no-checksum", "same-checksum"])
async def test_a_metadata_save_stores_a_revision_that_brings_no_other_content(
    graph: object, org_id: str, checksum: str | None,
) -> None:
    """Without a checksum this is also what an edit sent only this way looks like, and nothing here can tell them
    apart: a connector that knows the content changed must send the content save."""
    processor, record_id = await _indexed_file(graph, org_id)

    await processor.on_record_metadata_update(
        await _as_the_source_has_it(graph, record_id, external_revision_id="2", md5_hash=checksum),
    )

    assert await _stored_values(graph, record_id) == ("COMPLETED", "old", "2", "a.txt")
    assert _all_events(processor) == []


async def test_a_content_save_with_another_checksum_under_the_same_revision_is_new_content(
    graph: object, org_id: str,
) -> None:
    processor, record_id = await _indexed_file(graph, org_id)

    await processor.on_record_content_update(await _as_the_source_has_it(graph, record_id, md5_hash="new"))

    assert await _stored_values(graph, record_id) == ("QUEUED", "new", "1", "a.txt")
    assert _all_events(processor) == ["updateRecord"]


_PEOPLE = ("alice", "bob", "carol", "dave", "erin")
_MOVED_AND_EDITED = {
    "parent_external_record_id": "B", "record_name": "renamed.txt", "external_revision_id": "2", "md5_hash": "new",
    "source_updated_at": _DATE, "rewrite_permissions": True,
}


class _Folders:
    """A file in folder ``A`` (alice reads it) with a grant of its own for carol; folder ``B`` is bob's. erin reads
    the record group only, which none of these items inherits from, so no step of a move may let her in."""

    def __init__(self, graph: object, processor: DataSourceEntitiesProcessor, org_id: str, run: str) -> None:
        self.graph, self.processor, self.org_id, self.run = graph, processor, org_id, run
        self.connector_id = f"files-{run}"

    def person(self, name: str) -> str:
        return f"{name}-{self.run}"

    def grant(self, name: str) -> Permission:
        return Permission(email=f"{self.person(name)}@example.com", entity_type=EntityType.USER, type=PermissionType.READ)

    def item(self, external_id: str, **values: object) -> FileRecord:
        """The item as its source has it: a new object for every call, as a connector builds it."""
        fields = {
            "org_id": self.org_id, "record_name": f"{external_id}.txt", "record_type": RecordType.FILE,
            "external_record_id": external_id, "external_revision_id": "1", "version": 0,
            "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.GOOGLE_DRIVE,
            "connector_id": self.connector_id, "external_record_group_id": "group",
            "record_group_type": RecordGroupType.DRIVE, "is_file": True, "md5_hash": "old", "size_in_bytes": 3,
        }
        fields.update(values)
        return FileRecord(**fields)

    async def readers(self, record_id: str) -> set[str]:
        return {
            name for name in _PEOPLE
            if record_id in (await self.graph.check_access(self.person(name), self.org_id, node_ids=[record_id])).node_ids
        }

    async def state(self, record_id: str) -> dict:
        document = await self.graph.get_document(record_id, RECORDS)
        node = f"{RECORDS}/{record_id}"
        edges = {
            name: sorted((edge.get("_to") or "") for edge in await self.graph.get_edges_from_node(node, name) or [])
            for name in (CollectionNames.BELONGS_TO.value, CollectionNames.INHERIT_PERMISSIONS.value)
        }
        kept = ("externalParentId", "recordName", "externalRevisionId", "md5Checksum", "sourceLastModifiedTimestamp")
        return {**{key: document.get(key) for key in kept}, **edges, "readers": await self.readers(record_id)}


async def _folders(graph: object, org_id: str) -> tuple[_Folders, str]:
    run = uuid.uuid4().hex[:10]
    now = get_epoch_timestamp_in_ms()
    stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
    processor, _ = await world(graph, org_id)
    processor.messaging_producer.send_message = AsyncMock(return_value=True)
    folders = _Folders(graph, processor, org_id, run)
    assert await graph.batch_upsert_nodes(
        [{"id": folders.connector_id, "orgId": org_id, "name": "Drive", "type": Connectors.GOOGLE_DRIVE.value,
          "appGroup": "Google Workspace", "scope": "team", "isActive": True, **stamps}],
        collection=CollectionNames.APPS.value,
    )
    keys = [folders.person(name) for name in _PEOPLE]
    assert await graph.batch_upsert_nodes(
        [{"id": key, "userId": key, "orgId": org_id, "email": f"{key}@example.com", "isActive": True, **stamps}
         for key in keys],
        collection=CollectionNames.USERS.value,
    )
    assert await graph.batch_create_edges(
        [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": folders.connector_id,
          "to_collection": CollectionNames.APPS.value, "syncState": "NOT_STARTED", "lastSyncUpdate": now, **stamps}
         for key in keys],
        collection=CollectionNames.USER_APP_RELATION.value,
    )
    group = RecordGroup(
        org_id=org_id, name="group", external_group_id="group", group_type=RecordGroupType.DRIVE,
        connector_name=Connectors.GOOGLE_DRIVE, connector_id=folders.connector_id,
    )
    await processor.on_new_record_groups([(group, [folders.grant("erin")])])
    folder = {"is_file": False, "md5_hash": None, "inherit_permissions": False}
    await processor.on_new_records([(folders.item("A", **folder), [folders.grant("alice")])])
    await processor.on_new_records([(folders.item("B", **folder), [folders.grant("bob")])])
    file = folders.item("file", parent_external_record_id="A", parent_record_type=RecordType.FILE)
    for name, value in _OLD_CONTENT_MARKS.items():
        setattr(file, name, value)
    await processor.on_new_records([(file, [folders.grant("carol")])])
    record_id = file.id
    assert await graph.batch_update_nodes(
        [{"id": record_id, "orgId": org_id, "indexingStatus": ProgressStatus.COMPLETED.value, "md5Checksum": "old",
          "sourceLastModifiedTimestamp": 1}],
        RECORDS,
    )
    return folders, record_id


# What connectors compare with their source besides the revision: a file hash, or a web page's two validators.
_OLD_CONTENT_MARKS = {"quick_xor_hash": "xor-old", "etag": "etag-old", "ctag": "modified-old"}
_NEW_CONTENT_MARKS = {"quick_xor_hash": "xor-new", "etag": "etag-new", "ctag": "modified-new"}


def _calls(
    folders: _Folders, *, content_follows: bool = True, stamped: ProgressStatus | None = None,
) -> list[Callable[[], Awaitable[None]]]:
    """What a connector does for one item that was moved, renamed, edited and shared differently: one object goes
    through all three saves."""
    status = {} if stamped is None else {"indexing_status": stamped.value}
    item = folders.item("file", parent_record_type=RecordType.FILE, **_NEW_CONTENT_MARKS, **_MOVED_AND_EDITED, **status)
    processor = folders.processor
    return [
        lambda: processor.on_record_metadata_update(item, content_follows=content_follows),
        lambda: processor.on_updated_record_permissions(item, [folders.grant("dave")]),
        lambda: processor.on_record_content_update(item),
    ]


async def _content_identity(graph: object, record_id: str) -> tuple:
    document = await graph.get_document(record_id, RECORDS)
    file = await graph.get_file_record_by_id(record_id)
    return (
        document["externalRevisionId"], document["md5Checksum"], document["sourceLastModifiedTimestamp"],
        file.quick_xor_hash, file.etag, file.ctag, document["indexingStatus"],
    )


@pytest.mark.parametrize("edges_dropped", [False, True], ids=["linked", "after-a-full-sync-unlinked-it"])
@pytest.mark.parametrize("stops_after", [0, 1, 2], ids=["runs-through", "stops-after-metadata", "stops-after-grants"])
async def test_an_item_moved_edited_and_reshared_keeps_its_content_identity_until_the_content_is_saved(
    graph: object, org_id: str, edges_dropped: bool, stops_after: int,
) -> None:
    before, after = {"alice", "carol"}, {"bob", "dave"}
    folders, record_id = await _folders(graph, org_id)
    assert await folders.readers(record_id) == before
    identity = await _content_identity(graph, record_id)
    if edges_dropped:
        await graph.delete_edges_from(record_id, RECORDS, CollectionNames.BELONGS_TO.value)

    for call in _calls(folders)[:stops_after]:
        await call()
        # What the next sync compares with its source is unchanged, so it sends the whole change again.
        assert await _content_identity(graph, record_id) == identity
        assert await folders.readers(record_id) <= before | after
    for call in _calls(folders):
        await call()
        assert await folders.readers(record_id) <= before | after

    state = await folders.state(record_id)
    assert state["readers"] == after, state
    assert (state["recordName"], state["externalParentId"]) == ("renamed.txt", "B"), state
    assert await _content_identity(graph, record_id) == ("2", "new", _DATE, "xor-new", "etag-new", "modified-new", "QUEUED"), state


async def test_a_permission_save_that_restores_the_links_keeps_the_stored_content_identity(
    graph: object, org_id: str,
) -> None:
    """A reshare that comes with new content, of an item whose links a full sync dropped: the permission save runs
    before the content save and restores them without naming the new content, so a sync that stopped there sees the
    change again."""
    folders, record_id = await _folders(graph, org_id)
    identity = await _content_identity(graph, record_id)
    await graph.delete_edges_from(record_id, RECORDS, CollectionNames.BELONGS_TO.value)

    _, grants, content = _calls(folders)
    await grants()
    assert await _content_identity(graph, record_id) == identity
    await content()

    assert await _content_identity(graph, record_id) == ("2", "new", _DATE, "xor-new", "etag-new", "modified-new", "QUEUED")


@pytest.mark.parametrize("save", ["metadata-save", "move"])
async def test_the_saved_access_lists_are_dropped_once_the_old_folder_no_longer_reaches_the_item(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, save: str,
) -> None:
    folders, record_id = await _folders(graph, org_id)
    seen: list[tuple[set[str], set[str]]] = []
    drop = folders.processor._access_changed

    async def _drop(*args: object) -> None:
        seen.append((set(args[0]), await folders.readers(record_id)))
        await drop(*args)

    monkeypatch.setattr(folders.processor, "_access_changed", _drop)

    if save == "move":
        item = folders.item("file", parent_record_type=RecordType.FILE, parent_external_record_id="B")
        await folders.processor.on_records_moved([("file", item, [])])
    else:
        await _calls(folders)[0]()

    # The connector's saved access lists are dropped, and when they are the old folder no longer reaches the item.
    dropped = [readers for connector_ids, readers in seen if folders.connector_id in connector_ids]
    assert dropped, seen
    assert "alice" not in dropped[-1], seen
    assert "alice" not in await folders.readers(record_id)


@pytest.mark.parametrize(
    ("stored_status", "stamped", "stored_after", "events"),
    [
        (ProgressStatus.AUTO_INDEX_OFF, None, ProgressStatus.QUEUED, ["updateRecord"]),
        (ProgressStatus.AUTO_INDEX_OFF, ProgressStatus.AUTO_INDEX_OFF, ProgressStatus.AUTO_INDEX_OFF, []),
        (ProgressStatus.FAILED, None, ProgressStatus.QUEUED, ["updateRecord"]),
        (ProgressStatus.COMPLETED, None, ProgressStatus.QUEUED, ["updateRecord"]),
    ],
    ids=["off-now-wanted", "off-and-stamped-off", "failed", "completed"],
)
async def test_the_content_save_is_not_held_to_the_outcome_the_earlier_saves_carried(
    graph: object, org_id: str, stored_status: ProgressStatus, stamped: ProgressStatus | None,
    stored_after: ProgressStatus, events: list[str],
) -> None:
    folders, record_id = await _folders(graph, org_id)
    assert await graph.batch_update_nodes(
        [{"id": record_id, "orgId": org_id, "indexingStatus": stored_status.value}], RECORDS,
    )
    folders.processor.messaging_producer.send_messages.reset_mock()
    folders.processor.messaging_producer.send_message.reset_mock()

    metadata, grants, content = _calls(folders, stamped=stamped)
    await metadata()
    assert (await graph.get_document(record_id, RECORDS))["indexingStatus"] == stored_status.value
    await grants()
    await content()

    assert (await graph.get_document(record_id, RECORDS))["indexingStatus"] == stored_after.value
    assert _all_events(folders.processor) == events


@pytest.mark.parametrize("missing", ["file-row", "record-but-a-placeholder"])
async def test_the_earlier_saves_store_no_mark_of_content_where_none_is_stored_yet(
    graph: object, org_id: str, missing: str,
) -> None:
    folders, record_id = await _folders(graph, org_id)
    if missing == "file-row":
        await graph.delete_nodes([record_id], CollectionNames.FILES.value)
    else:
        assert await graph.batch_update_nodes(
            [{"id": record_id, "orgId": org_id, "isPlaceholder": True, "externalRevisionId": "",
              "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value}],
            RECORDS,
        )
    folders.processor.messaging_producer.send_messages.reset_mock()
    folders.processor.messaging_producer.send_message.reset_mock()

    metadata, grants, content = _calls(folders)
    await metadata()
    document = await graph.get_document(record_id, RECORDS)
    if missing == "file-row":
        # What SharePoint and OneDrive compare: no stored hash differs from the source's, so the next sync reads again.
        file = await graph.get_file_record_by_id(record_id)
        assert file is None or (file.quick_xor_hash, file.etag, file.ctag) == (None, None, None)
        assert document["externalRevisionId"] == "1"
    else:
        assert not document.get("externalRevisionId")
        assert document["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
    await grants()
    await content()

    document = await graph.get_document(record_id, RECORDS)
    assert (document["externalRevisionId"], document["indexingStatus"]) == ("2", ProgressStatus.QUEUED.value)
    assert len(_all_events(folders.processor)) == 1


async def _renames_by_sync(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    read.record_name = "renamed.txt"
    await processor.on_new_records([(read, [])])


async def _renames_by_backfill(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    read.record_name = "renamed.txt"
    await processor.batch_upsert_records([read])


@pytest.mark.parametrize(
    "write", [_renames, _moves_to_a_folder, _replaces, _renames_by_sync, _renames_by_backfill],
    ids=["rename", "move", "replace", "sync-save", "batch-save"],
)
async def test_a_save_works_in_the_default_mode_with_its_org_bound(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, write: Callable[..., Awaitable[None]],
) -> None:
    """``ORG_CONTEXT_MODE=enforce`` is the default: every org-scoped access of a save names the org bound to it."""
    processor, record_id = await world(graph, org_id)
    read = await graph.get_file_record_by_id(record_id)
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")

    async def save() -> None:
        with bind_optional(OrgContext(org_id, None, "job", "job:test", "t")):
            await write(processor, read)

    await asyncio.create_task(save(), context=contextvars.Context())

    stored = {_replaces: {"externalRevisionId": "replaced"}, _moves_to_a_folder: {"externalParentId": "folder"}}
    expected = _in_org(stored.get(write, {"recordName": "renamed.txt"}), org_id)
    document = await graph.get_document(record_id, RECORDS)
    assert {key: document.get(key) for key in expected} == expected, document


async def _in_its_own_context(save: Callable[[], Awaitable[None]], context: OrgContext | None) -> None:
    async def run() -> None:
        with bind_optional(context):
            await save()

    await asyncio.create_task(run(), context=contextvars.Context())


@pytest.mark.parametrize(
    "write", [_renames, _moves_to_a_folder, _replaces, _renames_by_sync, _renames_by_backfill],
    ids=["rename", "move", "replace", "sync-save", "batch-save"],
)
async def test_a_save_with_no_org_bound_reads_under_its_processors_org(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, write: Callable[..., Awaitable[None]],
) -> None:
    """The read of the stored rows asks nothing new of a caller: with no org bound it names the processor's own.
    PostgreSQL asks every statement for a bound org, so there such a save is refused as it always was."""
    processor, record_id = await world(graph, org_id)
    read = await graph.get_file_record_by_id(record_id)
    before = await graph.get_document(record_id, RECORDS)
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")

    if type(graph).__name__.startswith("Postgres"):
        with pytest.raises(MissingOrgContext):
            await _in_its_own_context(lambda: write(processor, read), None)
        assert await graph.get_document(record_id, RECORDS) == before
        return

    await _in_its_own_context(lambda: write(processor, read), None)

    stored = {_replaces: {"externalRevisionId": "replaced"}, _moves_to_a_folder: {"externalParentId": "folder"}}
    expected = _in_org(stored.get(write, {"recordName": "renamed.txt"}), org_id)
    document = await graph.get_document(record_id, RECORDS)
    assert {key: document.get(key) for key in expected} == expected, document


@pytest.mark.parametrize("who", ["another-org-bound", "no-org-at-all", "processor-of-another-org"])
async def test_a_save_that_cannot_name_the_records_org_is_refused(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch, who: str,
) -> None:
    """The org for the read is the bound one or the processor's, never the record's: a save bound to another org, or
    with none bound and a processor that has none or another's, reads, locks and writes nothing."""
    processor, record_id = await world(graph, org_id)
    record = await graph.get_file_record_by_id(record_id)
    before = await graph.get_document(record_id, RECORDS)
    other = uuid.uuid4().hex[:24]
    record.record_name = "renamed.txt"
    processor.org_id = {"another-org-bound": org_id, "no-org-at-all": "", "processor-of-another-org": other}[who]
    context = OrgContext(other, None, "job", "job:test", "t") if who == "another-org-bound" else None
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")

    with pytest.raises((MissingOrgContext, OrgMismatch)):
        await _in_its_own_context(lambda: processor.batch_upsert_records([record]), context)

    assert await graph.get_document(record_id, RECORDS) == before


async def test_another_writers_change_is_never_lost_to_a_save(
    graph: object, org_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """200 races: somebody else changes the record at the last moment before a save writes or commits. A change that
    was accepted is still there afterwards, on every store."""
    saves = [_renames, _moves_to_a_folder, _renames_by_sync, _renames_by_backfill, _sets_permissions]
    processor, record_id = await world(graph, org_id)
    upsert, commit = graph.batch_upsert_records, graph.commit_transaction
    race: dict = {}

    async def other_writer() -> None:
        if "value" in race and "task" not in race:
            race["task"] = asyncio.create_task(graph.update_node(record_id, RECORDS, {"md5Checksum": race["value"]}))
            # Done at once on ArangoDB; Neo4j and PostgreSQL may keep it waiting until the save commits.
            await asyncio.wait({race["task"]}, timeout=0.2)

    async def upsert_after_the_other(*args: object, **kwargs: object) -> object:
        await other_writer()
        return await upsert(*args, **kwargs)

    async def commit_after_the_other(*args: object, **kwargs: object) -> object:
        await other_writer()
        return await commit(*args, **kwargs)

    monkeypatch.setattr(graph, "batch_upsert_records", upsert_after_the_other)
    monkeypatch.setattr(graph, "commit_transaction", commit_after_the_other)
    kept, refused, lost, failed = 0, 0, [], []
    for n in range(200):
        race.clear()
        read = await graph.get_file_record_by_id(record_id)
        save = saves[n % len(saves)]
        race["value"] = f"other-{n}"
        try:
            await save(processor, read)
        except Exception as error:
            failed.append(f"{save.__name__}: {type(error).__name__}")
        assert "task" in race, f"{save.__name__} neither wrote nor committed"
        accepted = (await asyncio.gather(race["task"], return_exceptions=True))[0] is True
        stored = (await graph.get_document(record_id, RECORDS)).get("md5Checksum")
        if not accepted:
            refused += 1
        elif stored == race["value"]:
            kept += 1
        else:
            lost.append(f"{n} {save.__name__}: stored {stored}")
    print(f"RACES {type(graph).__name__} kept={kept} refused={refused} lost={len(lost)} saves_failed={len(failed)}")
    assert not lost and not failed, (lost[:10], failed[:10])
    assert kept + refused == 200


async def _sets_permissions(processor: DataSourceEntitiesProcessor, read: FileRecord) -> None:
    await processor.on_updated_record_permissions(read, [])


async def test_a_row_a_save_only_read_is_not_committed_over_a_change(graph: object, org_id: str) -> None:
    """200 races with a save that locks and reads a record and writes nothing: a change somebody else committed before
    the save's commit is what the committed save read. They wait for it, or it is run again."""
    processor, record_id = await world(graph, org_id)
    record = await graph.get_file_record_by_id(record_id)
    waited, ran_again, stale = 0, 0, []

    @retry_on_deadlock()
    async def reads(processor: DataSourceEntitiesProcessor, race: dict) -> str:
        race["attempts"] += 1
        async with processor.data_store_provider.transaction(explicit=True) as tx_store:
            await tx_store.lock_stored_records([record], org_id)
            seen = (await tx_store.get_record_by_key(record_id, raise_on_error=True))["md5Checksum"]
            if "task" not in race:
                race["task"] = asyncio.create_task(graph.update_node(record_id, RECORDS, {"md5Checksum": race["value"]}))
                await asyncio.wait({race["task"]}, timeout=0.2)
                race["before_the_commit"] = race["task"].done() and not race["task"].exception() and race["task"].result() is True
        return seen

    for n in range(200):
        race = {"value": f"only-read-{n}", "attempts": 0}
        seen = await reads(processor, race)
        await asyncio.gather(race["task"], return_exceptions=True)
        ran_again += race["attempts"] > 1
        waited += not race["before_the_commit"]
        if race["before_the_commit"] and seen != race["value"]:
            stale.append(n)
    print(f"RACES-READ-ONLY {type(graph).__name__} ran_again={ran_again} waited={waited} stale={len(stale)}")
    assert not stale, stale[:10]


async def test_a_record_a_save_holds_as_present_is_not_deleted_under_it(graph: object, org_id: str) -> None:
    """``lock_record_if_present``, then a delete by somebody else, in its own transaction, before the commit: the delete
    waits or is refused."""
    processor, record_id = await world(graph, org_id)
    steps: list[str] = []

    async def delete() -> None:
        async with processor.data_store_provider.transaction(explicit=True) as other:
            steps.append("B inside its transaction, deletes")
            await graph.delete_nodes([record_id], RECORDS, transaction=other.txn)
        steps.append("B committed its delete")

    async with processor.data_store_provider.transaction(explicit=True) as tx_store:
        assert await tx_store.lock_record_if_present(record_id, org_id)
        steps.append("A inside its transaction, holds the record")
        other = asyncio.create_task(delete())
        done, _ = await asyncio.wait({other}, timeout=3)
        under = bool(done) and other.exception() is None
        steps.append(f"B while A holds: {'waiting' if not done else 'committed' if under else type(other.exception()).__name__}")
        steps.append("A commits")
    refused = (await asyncio.gather(other, return_exceptions=True))[0]
    if isinstance(refused, BaseException):
        await delete()  # the same delete goes through once A has committed: it was A's hold that refused it
    left = await graph.get_document(record_id, RECORDS)
    print(f"STEPS held-record {type(graph).__name__}: " + " | ".join(steps))
    assert "B inside its transaction, deletes" in steps[: steps.index("A commits")], steps
    assert not under, f"the record was deleted under the save that held it: {steps}"
    assert not left, steps

