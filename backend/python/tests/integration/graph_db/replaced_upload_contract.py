"""A collection file is replaced and the event of the new content is lost: the stranded sweep sends it.

The save goes through the real knowledge-base service and entities processor. Run against a real store by the test modules
beside this one."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from app import indexing_main
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.core.org_context import for_org
from app.models.entities import FileRecord, RecordType
from app.modules.pipeline.fingerprint import content_revision
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORDS = CollectionNames.RECORDS.value
S = ProgressStatus
LOG = logging.getLogger("replaced-upload")
HOUR_MS = 3_600_000
OLD, NEW, THIRD = b"old text", b"new text", b"third text"


class Broker:
    """Takes what is sent, unless told to refuse it."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.refuses = False

    def _take(self, kind: str, key: str | None) -> bool:
        if self.refuses:
            raise ConnectionError("no broker")
        self.sent.append((kind, str(key)))
        return True

    # The names are those of ``IMessagingProducer``: the product passes them by keyword.
    async def send_message(self, topic: str, message: dict[str, Any], key: str | None = None) -> bool:
        return self._take(message["eventType"], key)

    async def send_messages(self, topic: str, messages: list[tuple[str, dict[str, Any]]]) -> list[bool]:
        return [self._take(message["eventType"], key) for key, message in messages]

    async def send_event(self, topic: str, event_type: str, payload: dict[str, Any], key: str | None = None) -> bool:
        return self._take(event_type, key)


class World:
    def __init__(self, provider: IGraphDBProvider, write_conflict: Callable[[], Exception]) -> None:
        self.provider, self.broker = provider, Broker()
        self.write_conflict = write_conflict    # what the store raises when two writers meet
        self.org = uuid.uuid4().hex[:24]
        self.user = f"user-{self.org}"
        self.made: dict[str, list[str]] = {}
        self.processor = processor = DataSourceEntitiesProcessor(LOG, GraphDataStore(LOG, provider), InMemoryConfigService())
        processor.org_id, processor.messaging_producer = self.org, self.broker
        self.service = KnowledgeBaseService(LOG, provider, MagicMock(), processor_for_kb=AsyncMock(return_value=processor))

    async def _nodes(self, collection: CollectionNames, *docs: dict[str, Any]) -> None:
        self.made.setdefault(collection.value, []).extend(doc["_key"] for doc in docs)
        assert await self.provider.batch_upsert_nodes(list(docs), collection.value)

    async def begin(self) -> None:
        await self._nodes(CollectionNames.ORGS, {"_key": self.org, "accountType": "enterprise", "isActive": True, "name": "o"})
        await self._nodes(CollectionNames.USERS, {
            "_key": f"ukey-{self.org}", "userId": self.user, "orgId": self.org, "email": f"{self.user}@example.com", "isActive": True,
        })
        created = await self.service.create_knowledge_base(user_id=self.user, org_id=self.org, name="Handbook")
        assert created and created.get("success") is not False, created
        self.kb = created["id"]
        self.made.setdefault(CollectionNames.APPS.value, []).append(self.kb)

    async def file(self, status: ProgressStatus, **fields: object) -> str:
        """A collection file whose last run of ``OLD`` ended with ``status``."""
        now = get_epoch_timestamp_in_ms() - HOUR_MS
        record = FileRecord(
            org_id=self.org, record_name=f"{uuid.uuid4().hex}.txt", record_type=RecordType.FILE, external_record_id=uuid.uuid4().hex,
            external_revision_id="1", version=0, origin=OriginTypes.UPLOAD, connector_name=Connectors.KNOWLEDGE_BASE, connector_id=self.kb,
            mime_type="text/plain", is_file=True, extension="txt", created_at=now, updated_at=now, source_created_at=now, source_updated_at=now,
        )
        await self._nodes(CollectionNames.RECORDS, {**record.to_arango_base_record(), "indexingStatus": status.value, **fields})
        await self._nodes(CollectionNames.FILES, {**record.to_arango_record(), "mimeType": record.mime_type})
        times = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
        mine = {**times, "from_id": record.id, "from_collection": RECORDS}
        for collection, edge in (
            (CollectionNames.IS_OF_TYPE, {**mine, "to_id": record.id, "to_collection": CollectionNames.FILES.value}),
            (CollectionNames.BELONGS_TO, {**mine, "to_id": self.kb, "to_collection": CollectionNames.APPS.value, "entityType": "KB"}),
        ):
            assert await self.provider.batch_create_edges([edge], collection=collection.value)
        return record.id

    async def replace(self, key: str, content: bytes, *, refused: bool = False, digest: bool = True) -> dict[str, Any]:
        """The upload of ``content`` over the file. Its event is lost: the broker refuses it, or drops it after taking it."""
        self.broker.refuses = refused
        try:
            await self.service.update_record(self.user, key, {}, file_metadata={
                "lastModified": get_epoch_timestamp_in_ms(), "size": len(content),
                **({"sha256Hash": hashlib.sha256(content).hexdigest()} if digest else {}),
            })
        finally:
            self.broker.refuses = False
        stored = await self.stored(key)
        assert stored["externalRevisionId"] != "1", "the save did not reach the store"
        return stored

    async def stored(self, key: str) -> dict[str, Any]:
        return await self.provider.get_document(key, RECORDS, raise_on_error=True)

    async def swept(self, key: str, *, hours: float = 2) -> list[str]:
        """The events the sweep sends for the record, ``hours`` from now."""
        self.broker.sent.clear()
        at = get_epoch_timestamp_in_ms() + int(hours * HOUR_MS)

        async def run(work: Any) -> Any:  # noqa: ANN401
            return await work

        with patch.object(indexing_main, "get_epoch_timestamp_in_ms", lambda: at):
            await indexing_main._republish_stranded_records(
                graph_provider=self.provider, logger=LOG, producer=self.broker, run_coordination=run, concurrency_manager=None,
                page_size=50, org_id=self.org, owned_connectors=[self.kb],
            )
        return [kind for kind, sent in self.broker.sent if sent == key]

    async def clean_up(self) -> None:
        for collection, keys in self.made.items():
            with contextlib.suppress(Exception):
                await self.provider.delete_nodes_and_edges(keys, collection)


@contextlib.asynccontextmanager
async def world_on(provider: IGraphDBProvider, write_conflict: Callable[[], Exception]) -> AsyncIterator[World]:
    world = World(provider, write_conflict)
    with for_org(world.org, job="replaced-upload-test"):
        try:
            await world.begin()
            yield world
        finally:
            await world.clean_up()


INDEXED = {"hasIndexedCopy": True, "virtualRecordId": "v1", "contentRev": content_revision(OLD), "lastIndexTimestamp": 1_700_000_000_000}


async def a_replaced_file_whose_event_is_lost_is_sent_again(world: World) -> None:
    """Whatever its last run ended with, and also when no run ever brought it a copy."""
    for status, fields in (
        (S.COMPLETED, INDEXED), (S.FAILED, {**INDEXED, "failedAt": 1_700_000_000_001}), (S.FAILED, {"failedAt": 1_700_000_000_001}),
        (S.EMPTY, {"hasIndexedCopy": False}), (S.FILE_TYPE_NOT_SUPPORTED, {}), (S.QUEUED, {"indexingAttempts": 0}),
    ):
        for refused in (True, False):
            key = await world.file(status, **fields)
            stored = await world.replace(key, NEW, refused=refused)
            waits = S.NOT_STARTED if refused else S.QUEUED
            assert stored["indexingStatus"] == waits.value, (status, refused)
            assert len(await world.swept(key)) == 1, (status, refused)
            assert await world.swept(key, hours=2.1) == [], "sent again before its next turn"


async def the_old_copy_is_found_while_the_new_file_waits(world: World) -> None:
    for status, fields in ((S.COMPLETED, INDEXED), (S.FAILED, {**INDEXED, "failedAt": 1_700_000_000_001})):
        key = await world.file(status, **fields)
        stored = await world.replace(key, NEW)
        assert (stored["indexingStatus"], stored["virtualRecordId"]) == (S.QUEUED.value, "v1"), status
        assert is_searchable_record(stored), status


async def the_same_bytes_leave_an_indexed_file_as_it_is(world: World) -> None:
    """Its event is settled without a parse, and a lost one leaves nothing undone."""
    for refused in (True, False):
        key = await world.file(S.COMPLETED, **INDEXED)
        stored = await world.replace(key, OLD, refused=refused)
        assert (stored["indexingStatus"], stored["contentRev"]) == (S.COMPLETED.value, content_revision(OLD))
        assert await world.swept(key) == []


async def the_same_bytes_are_no_reason_to_skip_a_file_that_is_not_indexed_from_them(world: World) -> None:
    for status, fields, digest in (
        (S.FAILED, {**INDEXED, "failedAt": 1_700_000_000_001}, True),    # its last run of these bytes failed
        (S.EMPTY, {**INDEXED, "hasIndexedCopy": False}, True),
        (S.COMPLETED, {**INDEXED, "contentRev": None}, True),           # indexed before the revision was kept
        (S.COMPLETED, INDEXED, False),                                   # sent without a digest
    ):
        key = await world.file(status, **fields)
        assert (await world.replace(key, OLD, refused=True, digest=digest))["indexingStatus"] == S.NOT_STARTED.value, (status, digest)
        assert len(await world.swept(key)) == 1, (status, digest)


async def a_file_held_back_from_indexing_stays_so(world: World) -> None:
    key = await world.file(S.AUTO_INDEX_OFF, **INDEXED)
    assert (await world.replace(key, NEW))["indexingStatus"] == S.AUTO_INDEX_OFF.value
    assert await world.swept(key) == []


@contextlib.contextmanager
def _between_the_read_and_the_save(world: World, happens: Any) -> Any:  # noqa: ANN401
    """``happens`` once the service has read the record it is about to save."""
    read, done = world.provider.get_file_record_by_id, []

    async def reading(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        record = await read(*args, **kwargs)
        if not done:
            done.append(True)
            await happens()
        return record

    with patch.object(world.provider, "get_file_record_by_id", reading):
        yield
    assert done, "the service did not read the record"


async def a_run_that_ends_while_the_file_is_replaced(world: World) -> None:
    """The service reads the file while it is being indexed; the run has ended when the save is written."""
    for end in (S.COMPLETED, S.FAILED, S.EMPTY):
        key = await world.file(S.IN_PROGRESS, **INDEXED)

        async def ends(_key: str = key, _end: ProgressStatus = end) -> None:
            assert await world.provider.update_node(_key, RECORDS, {"indexingStatus": _end.value})

        with _between_the_read_and_the_save(world, ends):
            stored = await world.replace(key, NEW, refused=True)
        assert stored["indexingStatus"] == S.NOT_STARTED.value, end
        assert len(await world.swept(key)) == 1, end


async def a_file_sent_for_indexing_by_hand_while_it_is_replaced(world: World) -> None:
    """The service reads the file as held back; someone has started its indexing when the save is written."""
    key = await world.file(S.AUTO_INDEX_OFF, **INDEXED)

    async def by_hand() -> None:
        assert await world.provider.update_node(key, RECORDS, {"indexingStatus": S.QUEUED.value})

    with _between_the_read_and_the_save(world, by_hand):
        stored = await world.replace(key, NEW, refused=True)
    assert stored["indexingStatus"] == S.NOT_STARTED.value
    assert len(await world.swept(key)) == 1


async def two_replacements_at_once_leave_the_file_waiting(world: World) -> None:
    """One brings the bytes the file is indexed from and has read it as finished; the other brings new ones meanwhile."""
    key = await world.file(S.COMPLETED, **INDEXED)

    async def other() -> None:
        await world.replace(key, NEW, refused=True)
        world.broker.refuses = True

    with _between_the_read_and_the_save(world, other):
        stored = await world.replace(key, OLD, refused=True)
    assert stored["indexingStatus"] == S.NOT_STARTED.value
    assert len(await world.swept(key)) == 1


async def a_status_stored_after_the_save_read_the_row_stays(world: World) -> None:
    """The same two, closer still: the other status lands between this save's read of the stored row and its write."""
    key = await world.file(S.COMPLETED, **INDEXED)
    write = world.processor._handle_updated_record

    async def writing(record: Any, existing: Any, tx_store: Any, *rest: Any) -> Any:  # noqa: ANN401
        assert existing.indexing_status == S.COMPLETED.value
        assert await world.provider.update_node(key, RECORDS, {"indexingStatus": S.NOT_STARTED.value}, tx_store.txn)
        return await write(record, existing, tx_store, *rest)

    with patch.object(world.processor, "_handle_updated_record", writing):
        stored = await world.replace(key, OLD, refused=True)
    assert stored["indexingStatus"] == S.NOT_STARTED.value
    assert len(await world.swept(key)) == 1


async def a_copy_that_took_a_result_is_compared_with_the_bytes_of_that_result(world: World) -> None:
    """Its own bytes may differ from them (two pages with the same text), and an older revision of its own must not count."""
    for number, (bytes_now, keeps) in enumerate(((OLD, True), (THIRD, False), (NEW, False))):
        md5 = hashlib.md5(b"the same text %d" % number).hexdigest()
        copy = await world.file(S.QUEUED, md5Checksum=md5, contentRev=content_revision(THIRD))
        done = await world.file(S.COMPLETED, **INDEXED, md5Checksum=md5, extractionStatus=S.COMPLETED.value)
        assert await world.provider.update_queued_duplicates_status(done, S.COMPLETED.value, "v1", run_md5=md5) == 1
        assert (await world.stored(copy))["contentRev"] == content_revision(OLD)
        stored = await world.replace(copy, bytes_now, refused=True)
        assert (stored["indexingStatus"] == S.COMPLETED.value) is keeps, bytes_now


async def a_new_upload_that_still_waits_for_its_file_is_not_sent(world: World) -> None:
    for status in (S.NOT_STARTED, S.QUEUED):
        key = await world.file(status, queuedAtTimestamp=1_700_000_000_000)
        assert await world.swept(key) == [], status


@contextlib.contextmanager
def _attempts(world: World, *, after_the_first: Any) -> Any:  # noqa: ANN401
    """The first attempt of a save writes, then loses to another writer and is rolled back. ``after_the_first`` happens
    before the second one begins."""
    provider = world.provider
    upsert, rollback = provider.batch_upsert_records, provider.rollback_transaction
    lost, happened = [], []

    async def loses_once(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        result = await upsert(*args, **kwargs)
        if not lost:
            lost.append(True)
            raise world.write_conflict()
        return result

    async def rolls_back(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        result = await rollback(*args, **kwargs)
        if lost and not happened:
            happened.append(True)
            await after_the_first()
        return result

    with patch.object(provider, "batch_upsert_records", loses_once), patch.object(provider, "rollback_transaction", rolls_back):
        yield
    assert happened, "the save was not run again"


async def a_save_run_again_does_not_store_the_status_its_first_attempt_kept(world: World) -> None:
    for kept, content in ((S.COMPLETED, OLD), (S.AUTO_INDEX_OFF, NEW)):
        for now in (S.NOT_STARTED, S.QUEUED, S.IN_PROGRESS, S.FAILED, S.COMPLETED):
            key = await world.file(kept, **INDEXED)

            async def another_writes(_key: str = key, _now: ProgressStatus = now) -> None:
                assert await world.provider.update_node(
                    _key, RECORDS, {"indexingStatus": _now.value, "contentRev": content_revision(THIRD)},
                )

            with _attempts(world, after_the_first=another_writes):
                stored = await world.replace(key, content, refused=True)
            assert (stored["indexingStatus"], stored.get("md5Checksum")) == (S.NOT_STARTED.value, None), (kept, now)
            assert len(await world.swept(key)) == 1, (kept, now)


async def a_save_run_again_keeps_what_is_stored_by_then(world: World) -> None:
    """The other way round: the first attempt read a file to be indexed, the second one that is finished or held back."""
    for now, content, md5 in ((S.COMPLETED, OLD, "of the old bytes"), (S.AUTO_INDEX_OFF, NEW, None)):
        key = await world.file(S.IN_PROGRESS, **INDEXED)

        async def another_writes(_key: str = key, _now: ProgressStatus = now) -> None:
            assert await world.provider.update_node(
                _key, RECORDS, {"indexingStatus": _now.value, "md5Checksum": "of the old bytes", "indexingAttempts": 1},
            )

        with _attempts(world, after_the_first=another_writes):
            stored = await world.replace(key, content)
        assert (stored["indexingStatus"], stored.get("md5Checksum"), stored["indexingAttempts"]) == (now.value, md5, 1)
        assert await world.swept(key) == []


async def a_file_deleted_between_two_attempts_is_stored_with_a_status(world: World) -> None:
    key = await world.file(S.COMPLETED, **INDEXED)

    async def deleted() -> None:
        await world.provider.delete_nodes_and_edges([key], RECORDS)
        assert await world.provider.get_document(key, RECORDS) is None

    with _attempts(world, after_the_first=deleted):
        stored = await world.replace(key, OLD, refused=True)
    assert stored.get("indexingStatus") == S.NOT_STARTED.value


async def the_same_bytes_leave_all_a_run_wrote(world: World) -> None:
    """The service read the file while it was being classified. What the save finds stored stays, as its event may be lost."""
    run = {
        "md5Checksum": "of the old bytes", "parsingStatus": S.COMPLETED.value, "extractionStatus": S.COMPLETED.value,
        "reason": "a note", "isVLMOcrProcessed": True, "processingStartedAt": None, "indexingAttempts": 1,
    }
    key = await world.file(S.COMPLETED, **{**INDEXED, **run, "extractionStatus": S.IN_PROGRESS.value, "processingStartedAt": 1})

    async def classified() -> None:
        assert await world.provider.update_node(key, RECORDS, {"extractionStatus": S.COMPLETED.value, "processingStartedAt": None})

    with _between_the_read_and_the_save(world, classified):
        stored = await world.replace(key, OLD, refused=True)
    assert {name: stored.get(name) for name in run} == run

    key = await world.file(S.AUTO_INDEX_OFF, **INDEXED, md5Checksum="of the old bytes")
    assert (await world.replace(key, NEW)).get("md5Checksum") is None, "the checksum of bytes the file no longer holds"


@contextlib.asynccontextmanager
async def _once_the_save_has_read_the_row(world: World, other: Any) -> AsyncIterator[list[asyncio.Task]]:  # noqa: ANN401
    """``other`` starts when a save has read the stored row and before it writes. It gets two seconds: with the row locked it
    waits for the commit, or is refused (ArangoDB) and may try again."""
    provider, read, others = world.provider, world.provider.get_record_by_external_id, []

    async def reading(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        found = await read(*args, **kwargs)
        if found and kwargs.get("transaction") and not others:
            others.append(asyncio.create_task(other()))
            await asyncio.wait(others, timeout=2)
        return found

    try:
        with patch.object(provider, "get_record_by_external_id", reading):
            yield others
    finally:  # the other writer is over before the world is cleaned up
        if others:
            _, pending = await asyncio.wait(others, timeout=60)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    assert others, "the save did not read the stored row in its transaction"


async def a_file_held_back_while_it_is_saved_stays_so_or_the_other_writer_is_told(world: World) -> None:
    key = await world.file(S.COMPLETED, **INDEXED)

    async def held_back() -> bool:
        return bool(await world.provider.update_node(key, RECORDS, {"indexingStatus": S.AUTO_INDEX_OFF.value}))

    async with _once_the_save_has_read_the_row(world, held_back) as others:
        await world.replace(key, NEW, refused=True)
    was_told = others[0].exception() is not None or others[0].result() is not True
    assert (await world.stored(key))["indexingStatus"] == (S.NOT_STARTED if was_told else S.AUTO_INDEX_OFF).value


async def a_rename_that_overlaps_a_replacement_does_not_bring_the_old_state_back(world: World) -> None:
    key = await world.file(S.COMPLETED, **INDEXED, md5Checksum="of the old bytes")

    async def replaced() -> None:
        await world.replace(key, NEW, refused=True)

    async with _once_the_save_has_read_the_row(world, replaced) as others:
        renamed = await world.service.update_record(world.user, key, {"recordName": "renamed.txt"})
        assert renamed["success"] is True, renamed
    others[0].result()
    stored = await world.stored(key)
    assert (stored["indexingStatus"], stored.get("md5Checksum")) == (S.NOT_STARTED.value, None)
    assert stored["recordName"] == "renamed.txt"
    assert len(await world.swept(key)) == 1


CASES = (
    a_replaced_file_whose_event_is_lost_is_sent_again,
    the_old_copy_is_found_while_the_new_file_waits,
    the_same_bytes_leave_an_indexed_file_as_it_is,
    the_same_bytes_are_no_reason_to_skip_a_file_that_is_not_indexed_from_them,
    a_file_held_back_from_indexing_stays_so,
    a_run_that_ends_while_the_file_is_replaced,
    a_file_sent_for_indexing_by_hand_while_it_is_replaced,
    two_replacements_at_once_leave_the_file_waiting,
    a_status_stored_after_the_save_read_the_row_stays,
    a_copy_that_took_a_result_is_compared_with_the_bytes_of_that_result,
    a_new_upload_that_still_waits_for_its_file_is_not_sent,
    a_save_run_again_does_not_store_the_status_its_first_attempt_kept,
    a_save_run_again_keeps_what_is_stored_by_then,
    a_file_deleted_between_two_attempts_is_stored_with_a_status,
    the_same_bytes_leave_all_a_run_wrote,
    a_file_held_back_while_it_is_saved_stays_so_or_the_other_writer_is_told,
    a_rename_that_overlaps_a_replacement_does_not_bring_the_old_state_back,
)


def case_id(case: Any) -> str:  # noqa: ANN401
    return case.__name__
