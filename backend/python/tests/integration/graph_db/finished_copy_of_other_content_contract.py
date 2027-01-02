"""A file has the bytes a finished file has, and the finished file's stored copy is of other content.

The first file was indexed with its earlier content. Then it got new content and is finished although its copy is the earlier one: its run
ended without an index and a rebuild of the whole index read the stored copy again, or a sync saved the checksum of the new content without a
run. The second file has the same new content: it is saved after that, or while the rebuild of the first one is at work, with its message still
in the queue. Two people read by search, full text and grep: one has the first file only, the other the second file only.

The rule: a file is pointed at another file's stored copy only when that copy names the checksum of its content, whatever the records say.

Shares the world of ``waiting_file_keeps_its_index_contract``. The runs, the rebuild and the save of the checksum are the product's over the real
graph and vector store. Replaced: the download, the broker, the embedding, and the answer whether the old copy is kept during a run.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import copy
import functools
import hashlib
import logging
import os
import shutil
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.events import events as events_module
from app.exceptions.indexing_exceptions import (
    DocumentProcessingError,
    IndexingError,
    PasswordProtectedError,
)
from app.models.entities import FileRecord, RecordType
from app.modules.indexing import keep_old_copy
from app.modules.indexing.vrid_guard import guard_virtual_record
from app.modules.pipeline import duplicates
from app.modules.pipeline.fingerprint import content_revision
from app.modules.reconciliation.service import ReconciliationMetadata
from app.modules.transformers.blob_storage import BlobStorage
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from app.modules.transformers.transformer import STORE_ONLY
from app.modules.transformers.vectorstore import VectorStore, VirtualRecordBusy
from app.services.graph_db.attr_rev import STORE_SET_FIELDS
from app.services.graph_db.common.record_visibility import HAS_INDEXED_COPY
from app.services.graph_db.conditions import EQ, Cond
from app.services.messaging.config import StreamMessage
from app.services.messaging.consumer_concurrency import (
    RequeueWithoutAttempt,
    backstop_give_up_reason,
)
from app.services.messaging.kafka.handlers import record as record_module
from app.utils import fetch_full_record
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import RETRIES_EXHAUSTED, RETRY_SCHEDULED
from tests.integration import (
    test_duplicate_copies_found_by_real_search_e2e as real_search,
)
from tests.integration.graph_db.waiting_file_after_an_empty_result_contract import (
    Service,
)
from tests.integration.graph_db.waiting_file_beside_a_kept_copy_contract import (
    NEW_TEXT,
    KeepingService,
)
from tests.integration.graph_db.waiting_file_keeps_its_index_contract import (
    COMPLETED,
    EARLIER,
    FAILED,
    NEW,
    NOW,
    OWN,
    QUEUED,
    RECORDS,
    WORDS,
    World,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

logger = logging.getLogger("finished-copy-of-other-content")
KEEP = pytest.mark.parametrize("keep", [True, False], ids=["old-copy-kept", "in-place"])
BEFORE = {"search": [EARLIER], "full text": [EARLIER], "grep": [EARLIER]}
AFTER = {"search": [NEW], "full text": [NEW], "grep": [NEW]}
NOWHERE: dict[str, list[str]] = {"search": [], "full text": [], "grep": []}
OFF_STATUS = ProgressStatus.AUTO_INDEX_OFF.value
#: What the start of a run writes on its record. The run writes these before it asks whether another record holds the copy, so
#: they change on a delivery that is handed back too. They are left out of the comparison; every other field must stay as it was.
STARTED = ("indexingStatus", "parsingStatus", "processingStartedAt", "contentRev", "updatedAtTimestamp", *STORE_SET_FIELDS)
#: What the start of a run (its count, when it first stood in line) and the hand-back (why, since when it waits again) write besides.
WAITS_AGAIN = ("firstQueuedAt", "indexingAttempts", "queuedAtTimestamp", "reason")


#: How the file's run on the new content ends. The first five leave the stored copy of the earlier content in place.
LOCKED, UNREADABLE, RETRIES, DOWNLOAD, OFF, EMBEDDING, STORING, NO_RUN, LOCKED_AT_DOWNLOAD, RETRIES_AT_DOWNLOAD = ENDS = (
    "locked", "cannot-be-read", "retries-used-up", "download-fails", "indexing-off", "embedding-fails", "storing-fails", "checksum-saved",
    "download-locked", "download-retries-used-up")
AT_DOWNLOAD = {
    DOWNLOAD: DocumentProcessingError("cannot be downloaded"), LOCKED_AT_DOWNLOAD: PasswordProtectedError("locked"),
    RETRIES_AT_DOWNLOAD: TimeoutError("source down"),
}
ERRORS = {
    LOCKED: PasswordProtectedError("locked"), UNREADABLE: DocumentProcessingError("cannot be read"), RETRIES: TimeoutError("model down"),
    EMBEDDING: TimeoutError("model down"), STORING: TimeoutError("storage down"), **AT_DOWNLOAD,
}
def _names(errors: list[Exception]) -> list[str]:
    return [type(error).__name__ for error in errors]


async def _named_by(record: Any) -> str | None:  # noqa: ANN401
    """The checksum the product writes into the stored copy."""
    seen: dict[str, Any] = {}

    async def store(_org: str, _record: str, _vrid: str, record_dict: dict[str, Any], **_: object) -> None:
        seen.update(record_dict)
        raise _SeenError

    blobs = object.__new__(BlobStorage)
    blobs.logger = logger
    blobs._store_record_dict = store  # type: ignore[method-assign]
    blobs._build_hierarchical_storage_path = AsyncMock(return_value="path")  # type: ignore[method-assign]
    with patch("app.services.paid_cache.orphan.ensure_record_alive", AsyncMock()), contextlib.suppress(_SeenError):
        await blobs.apply(SimpleNamespace(record=record, settings={}))
    return seen.get("md5_hash")


def _text_in(record: Any) -> str:  # noqa: ANN401
    given = record.block_containers.model_dump_json()
    return next(name for name, word in WORDS.items() if word in given)


class _SeenError(Exception):
    pass


class Runs(KeepingService):
    """``keep``: a run writes beside the old copy, or over it. Each stored copy names the md5 the record had in the run that wrote it."""

    def __init__(self, world: World, *, keep: bool, sends: str = "md5") -> None:
        super().__init__(world)
        self.keep, self.sends, self.content, self.fails = keep, sends, NEW_TEXT, ""
        self.forced = False  # an administrator's Force reindex
        self.raised: list[Exception] = []  # what the runs ended with
        self.source_reads = 0  # a run of a file reads its source; a rebuild on the stored copy does not
        self.rebuilt: set[str] = set()  # the records whose rebuild run is at work
        self.meanwhile: Any = None  # awaited once, while a rebuild run is at work
        self.moments: dict[str, Any] = {}  # awaited once: at the "parse" of a run, or when it has "stored" its copy
        events = self.handler.event_processor
        # The writes that end a rebuild are the product's.
        self.sink = SinkOrchestrator(
            AsyncMock(), events.sink_orchestrator.blob_storage, SimpleNamespace(apply=self._embed_again, require_epochs_current=AsyncMock()),
            world.graph, logger, self.handler.config_service)
        # The write that ends a file with nothing to index is the product's too.
        events.processor.document_extraction.graph_provider = world.graph
        events.processor.sink_orchestrator.blob_storage.get_actual_content_path = AsyncMock(
            side_effect=lambda _org, vrid: "stored/path" if vrid in world.copies else None)
        # A run that writes in place removes the old points first, with the product's own removal.
        store = object.__new__(VectorStore)
        store.logger, store.vector_db_service = logger, world.vectors
        store.collection_registry, store._record_context = events.sink_orchestrator.vector_store.collection_registry, events.sink_orchestrator.vector_store._record_context
        events.sink_orchestrator.vector_store.purge_record_vectors = store.purge_record_vectors
        count = events._vrid_has_points_in
        # The points of a finished file are counted in the collection of the world, not in the one the configuration names.
        events._vrid_has_points_in = lambda org_id, vrid, _collection: count(org_id, vrid, world.collection)  # type: ignore[method-assign]
        self.new_md5 = events._hash_for_dedup(NEW_TEXT, "FILE", "text/plain")
        parse = events.processor.process_md_document

        async def parsed(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:  # noqa: ANN401
            await self._now("parse")
            async for event in parse(*args, **kwargs):
                yield event

        events.processor.process_md_document = parsed

    async def _now(self, moment: str) -> None:
        happens = self.moments.pop(moment, None)
        if happens is not None:
            await asyncio.create_task(happens(), context=contextvars.copy_context())

    @property
    def checksum(self) -> str | None:
        """What the source sends for the new content."""
        return {"md5": self.new_md5, "base64": base64.b64encode(bytes.fromhex(self.new_md5)).decode(), "none": None}[self.sends]

    async def _index(self, ctx: Any) -> None:  # noqa: ANN401
        world, record, rebuild = self.world, ctx.record, ctx.record.id in self.rebuilt
        who = next(w for w, key in world.ids.items() if key == record.id)
        if rebuild:
            await self.sink.index(ctx)
            return
        if self.fails == EMBEDDING:
            raise ERRORS[EMBEDDING]
        if self.fails == STORING:
            await self._store(who, ctx, NEW)
            raise ERRORS[STORING]
        if ctx.settings.get(STORE_ONLY):
            await self._store(who, ctx, _text_in(record))
            await self.sink._mark_parse_now_stored(ctx, await world.stored(who), required=True)
            return
        text = _text_in(record)
        await self._store(who, ctx, text)
        await self._embed(ctx)
        await self._now("stored")
        run = keep_old_copy.current_swap(record.id, record.virtual_record_id)
        if run is None:
            await Service._index(self, ctx)
        else:
            assert await self.swap.commit(ctx, run, {"indexingStatus": COMPLETED, HAS_INDEXED_COPY: True})
            await self.swap.finish(ctx, run)

    async def _store(self, who: str, ctx: Any, text: str) -> None:  # noqa: ANN401
        """The product's write of the content, down to the store."""
        async def kept(_ctx: Any) -> None:  # noqa: ANN401
            vrid, world = ctx.record.virtual_record_id, self.world
            if await world.graph.get_records_by_virtual_record_id(vrid, raise_on_error=True) == [world.ids[who]]:
                # An id has one stored document, and the write of its only holder moves it to that file's place.
                for drive in {*world.drives.values()} - {world.drives[who]}:
                    shutil.rmtree(os.path.join(real_search._records_dir(world.search), drive, vrid), ignore_errors=True)
            world.store_copy(who, vrid, text)
            self.world.copies[vrid]["md5_hash"] = await _named_by(ctx.record)

        self.sink.blob_storage.apply = kept
        await self.sink.write_blob(ctx)

    async def _embed_again(self, ctx: Any) -> None:  # noqa: ANN401
        """The work of a rebuild run, between the read of the stored copy and the writes that end it."""
        meanwhile, self.meanwhile = self.meanwhile, None
        if meanwhile is not None:
            await asyncio.create_task(meanwhile(), context=contextvars.copy_context())
        await self._embed(ctx)

    async def _embed(self, ctx: Any) -> str:  # noqa: ANN401
        """The points of the text the run was given, over the ones there are."""
        world, record = self.world, ctx.record
        who = next(w for w, key in world.ids.items() if key == record.id)
        text = _text_in(record)
        await world.vectors.delete_points(
            world.collection, await world.vectors.filter_collection(must={"orgId": world.org, "virtualRecordId": record.virtual_record_id}))
        others = [w for w in world.ids if w != who and (await world.stored(w)).get("virtualRecordId") == record.virtual_record_id]
        await world.write_points(who, record.virtual_record_id, text, record=record, shared_with=others)
        return text

    async def handle(self, event_type: str, payload: dict[str, Any]) -> None:
        rebuild = payload["recordId"] if payload.get("vectorDbOnly") else None
        download = AsyncMock(return_value={"data": self.content}, side_effect=AT_DOWNLOAD.get(self.fails))
        if rebuild:
            self.rebuilt.add(rebuild)
        try:
            with (
                patch.object(record_module, "generate_jwt", AsyncMock(return_value="t")),
                patch.object(record_module, "make_api_call", download),
                patch.object(keep_old_copy, "swap_allowed", AsyncMock(return_value=self.keep)),
                # What the flag means to the run; the lock of the paid results, which it also opens, needs a Redis.
                patch.object(events_module, "refresh_requested", lambda _payload: self.forced),
            ):
                async for _ in self.handler.process_event(event_type, payload):
                    pass
        except Exception as error:
            # A download that fails for a reason nobody named is raised on as a plain exception with its text.
            known = (*(type(e) for e in ERRORS.values()), IndexingError, RequeueWithoutAttempt)
            if not isinstance(error, known) and str(error) != str(AT_DOWNLOAD.get(self.fails)):
                raise
            self.raised.append(error)
            self.last = event_type, payload
        finally:
            self.source_reads += download.await_count
            self.rebuilt.discard(rebuild or "")

    async def gets_the_new_content(self, who: str, end: str = "") -> None:
        """The file is saved with the new content, and its run ends as ``end`` (well, without one)."""
        world = self.world
        if end == NO_RUN:
            await self.sync_saves(who, self.checksum)
            return
        await world.write(who, md5Checksum=self.checksum)
        if end == OFF:
            await world.write(who, indexingStatus=ProgressStatus.AUTO_INDEX_OFF.value)
            return
        self.fails, self.error = end, ERRORS[end] if end in (LOCKED, UNREADABLE, RETRIES) else None
        try:
            await self.saved(who)
        finally:
            self.fails, self.error = "", None

    async def sync_saves(self, who: str, md5: str | None) -> None:
        """A sync saves what the source says about the file, its checksum among it, and sends no index run."""
        world = self.world
        entities = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, world.graph), InMemoryConfigService())
        entities.org_id = world.org
        entities.messaging_producer = SimpleNamespace(send_message=AsyncMock(), send_messages=AsyncMock(return_value=[]))
        record = await world.graph.get_record_by_id(world.ids[who])
        record.md5_hash = md5
        await entities.on_record_metadata_update(record)

    async def opened(self, who: str, reader: str) -> None:
        """Somebody opens a file that is not indexed because automatic indexing is off: its content is read and stored, and nothing else."""
        w, stored = self.world, await self.world.stored(who)
        await self.handle(EventTypes.REINDEX_RECORD.value, {
            "recordId": w.ids[who], "orgId": w.org, "mimeType": "text/plain", "extension": "txt", "connectorName": stored["connectorName"],
            "connectorId": w.drives[who], "recordType": "FILE", "parseNow": True, "requestedByUserId": reader, "is_final_failure": True,
        })

    async def own_message(self, who: str) -> None:
        """The message of the file's save reaches the front of the queue."""
        w, stored = self.world, await self.world.stored(who)
        await self.handle(EventTypes.NEW_RECORD.value, {
            "recordId": w.ids[who], "orgId": w.org, "recordName": f"{who}.txt", "mimeType": "text/plain", "extension": "txt",
            "connectorName": stored["connectorName"], "connectorId": w.drives[who], "origin": OriginTypes.CONNECTOR.value, "recordType": "FILE",
            "version": 1, "is_final_failure": True,
        })

    async def reindexed(self, who: str, *, force: bool) -> None:
        """Somebody asks for the file to be indexed again: the message of the product's reindex, or of its Force reindex."""
        record = await self.world.graph.get_record_by_id(self.world.ids[who])
        # The files of the world are read as text, whatever the record says they are.
        payload = {**DataSourceEntitiesProcessor._reindex_event_payload(record, vector_db_only=False), "mimeType": "text/plain", "extension": "txt"}
        self.forced = force
        try:
            await self.handle(EventTypes.REINDEX_RECORD.value, {**payload, "is_final_failure": True})
        finally:
            self.forced = False

    def sent_runs(self) -> list[str]:
        """The records whose run the handler sent and nobody has handled yet."""
        kinds = (EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value)
        sent = [call.kwargs for call in self.handler.producer.send_event.await_args_list]
        return [call["payload"]["recordId"] for call in sent if call["event_type"] in kinds]

    async def sent_runs_are_handled(self) -> None:
        """The messages the handler itself sent are handled, until none is left."""
        send = self.handler.producer.send_event
        while send.await_args_list:
            calls = [call.kwargs for call in send.await_args_list]
            send.reset_mock()
            for call in calls:
                if call["event_type"] in (EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value):
                    await self.handle(call["event_type"], {**call["payload"], "is_final_failure": True})


async def _indexed(world: World, who: str, text: str) -> str:
    vrid = await world.index(who, text)
    world.copies[vrid]["md5_hash"] = (await world.stored(who))["md5Checksum"]
    return vrid


async def _add_file(world: World, name: str) -> None:
    """One more file, in the drive of the second one."""
    world.ids[name], world.drives[name] = str(uuid.uuid4()), world.drives["waiting"]
    world.search.ids.append(world.ids[name])
    await world.graph.batch_upsert_records([FileRecord(
        id=world.ids[name], org_id=world.org, record_name=f"{name}.txt", record_type=RecordType.FILE, external_record_id=world.ids[name],
        version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id=world.drives[name], mime_type="text/plain",
        is_file=True, extension="txt", size_in_bytes=64,
    )])


async def _add_reader_of_the_first(world: World) -> str:
    user, key, stamps = f"other-{world.reader}", f"key-other-{world.reader}", {"createdAtTimestamp": NOW, "updatedAtTimestamp": NOW}
    await world.graph.batch_upsert_nodes([{
        "id": key, "userId": user, "orgId": world.org, "email": f"{user}@example.com", "fullName": "f", "isActive": True, **stamps,
    }], CollectionNames.USERS.value)
    mine = {"from_id": key, "from_collection": CollectionNames.USERS.value, **stamps}
    await world.graph.batch_create_edges([{
        **mine, "to_id": world.drives["first"], "to_collection": CollectionNames.APPS.value, "syncState": "COMPLETED", "lastSyncUpdate": NOW,
    }], CollectionNames.USER_APP_RELATION.value)
    await world.graph.batch_create_edges([{**mine, "to_id": world.ids["first"], "to_collection": RECORDS, "role": "OWNER", "type": "USER"}],
                                         CollectionNames.PERMISSION.value)
    world.search.ids.append(key)
    return user


async def _read_both(world: World, reader_of_first: str) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """What the reader of the first file gets, and what the reader of the second one gets."""
    second = await world.reads()
    reader, ids = world.reader, world.ids
    world.reader, world.ids = reader_of_first, {**ids, "waiting": ids["first"]}
    try:
        return await world.reads(), second
    finally:
        world.reader, world.ids = reader, ids


@pytest.fixture
async def two_readers(world: World) -> AsyncIterator[str]:
    yield await _add_reader_of_the_first(world)


async def _opens(world: World, reader: str, who: str) -> bool:
    found = await fetch_full_record._fetch_multiple_records_impl(
        record_ids=[world.ids[who]], virtual_record_id_to_result={}, graph_provider=world.graph, blob_store=world, org_id=world.org, user_id=reader,
    )
    return bool(found.get("ok"))


def _text_of(world: World, vrid: str) -> str:
    stored = str(world.copies[vrid]["block_containers"])
    return next(name for name, word in WORDS.items() if word in stored)


def _all_of(text: str) -> dict[str, list[str]]:
    return {"search": [text], "full text": [text], "grep": [text]}


CASES = [
    pytest.param(end, sends, second, rebuilt, keep, id="-".join((end, sends, second, "rebuilt" if rebuilt else "no-rebuild", "kept" if keep else "in-place")))
    for end in ENDS for sends in ("md5", "base64", "none") for second in ("new", "indexed", "waiting") for rebuilt in (True, False)
    for keep in (True, False)
    if (rebuilt or second != "waiting") and (keep or sends == "md5")
]


@pytest.mark.parametrize(("end", "sends", "second", "rebuilt", "keep"), CASES)
async def test_a_file_never_gets_a_finished_files_copy_of_other_content(
    world: World, two_readers: str, end: str, sends: str, second: str, rebuilt: bool, keep: bool,
) -> None:
    runs = Runs(world, keep=keep, sends=sends)
    held = await _indexed(world, "first", EARLIER)
    if second == "indexed":
        await _indexed(world, "waiting", OWN)
    await runs.gets_the_new_content("first", end)
    if second == "waiting":
        async def saved_meanwhile() -> None:
            await world.write("waiting", md5Checksum=runs.checksum, indexingStatus=QUEUED)

        runs.meanwhile = saved_meanwhile
    if rebuilt:
        await runs.rebuild_vectors("first")
    first = await world.stored("first")
    on_new_copy = world.copies[first["virtualRecordId"]]["md5_hash"] == runs.new_md5
    # Saved without a run and without a checksum: only the source knows that the file has new content.
    known = not (end == NO_RUN and sends == "none")
    if end == NO_RUN and sends == "md5" and not rebuilt:
        assert (first["indexingStatus"], first["md5Checksum"], first["virtualRecordId"]) == (COMPLETED, runs.new_md5, held)
        assert not on_new_copy, "the first file is finished, and its copy is of its earlier content"
    if second == "waiting" and runs.meanwhile is None:
        await runs.sent_runs_are_handled()
        await runs.own_message("waiting")
    else:
        await runs.gets_the_new_content("waiting")
    await runs.sent_runs_are_handled()

    of_first, of_second = await _read_both(world, two_readers)
    stored = await world.stored("waiting")
    assert of_second == AFTER, f"the reader of the second file gets {of_second}; it holds {stored.get('virtualRecordId')}, the first file {held}"
    assert (stored["indexingStatus"], stored["md5Checksum"]) == (COMPLETED, runs.new_md5)
    assert world.copies[stored["virtualRecordId"]]["md5_hash"] == runs.new_md5
    now = await world.stored("first")
    if rebuilt and known:
        assert (first["indexingStatus"] == COMPLETED) is on_new_copy, "a rebuild finishes the file only on a copy of its content"
        # Its own run was sent and has ended; with indexing off for the file, none is made.
        assert (now["indexingStatus"], of_first) == ((OFF_STATUS, BEFORE) if end == OFF else (COMPLETED, AFTER))
    else:  # as it was before the second file was handled
        assert [now.get(f) for f in ("indexingStatus", "virtualRecordId", "md5Checksum")] == [
            first.get(f) for f in ("indexingStatus", "virtualRecordId", "md5Checksum")]
    if now["indexingStatus"] == COMPLETED:
        assert of_first == _all_of(_text_of(world, now["virtualRecordId"]))

    # The first file's own content update comes last, and does not take its earlier copy back.
    await runs.gets_the_new_content("first")
    await runs.sent_runs_are_handled()
    assert await _read_both(world, two_readers) == (AFTER, AFTER)


@KEEP
@pytest.mark.parametrize("end", [LOCKED, NO_RUN])
async def test_a_file_indexed_while_the_first_one_is_rebuilt_keeps_its_own_copy(world: World, two_readers: str, end: str, keep: bool) -> None:
    """The second file does not wait for a record that is being rebuilt. Its run gives a first file that waits the new copy; one that is locked
    keeps its status, and takes the copy in the run the rebuild sends it for. The rebuild, which read the earlier copy, does not put it back."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    await runs.gets_the_new_content("first", end)
    during = []

    async def indexed_meanwhile() -> None:
        await runs.gets_the_new_content("waiting")
        during.extend([await world.stored("first"), await world.stored("waiting")])

    runs.meanwhile = indexed_meanwhile
    await runs.rebuild_vectors("first")
    await runs.sent_runs_are_handled()
    assert [d["indexingStatus"] for d in during] == [ProgressStatus.PASSWORD_PROTECTED.value if end == LOCKED else COMPLETED, COMPLETED]
    first, second = await world.stored("first"), await world.stored("waiting")
    assert await _read_both(world, two_readers) == (AFTER, AFTER)
    assert (first["indexingStatus"], first["virtualRecordId"] == held) == (COMPLETED, False)
    assert (second["indexingStatus"], second["virtualRecordId"]) == (COMPLETED, during[1]["virtualRecordId"])
    assert world.copies[second["virtualRecordId"]]["md5_hash"] == runs.new_md5

    # The message of the first file's save is still in the queue, and then it is saved once more.
    await runs.own_message("first")
    assert await _read_both(world, two_readers) == (AFTER, AFTER)
    await runs.gets_the_new_content("first")
    await runs.sent_runs_are_handled()
    assert await _read_both(world, two_readers) == (AFTER, AFTER)


@KEEP
@pytest.mark.parametrize("names", ["checksum", "no-checksum"])
@pytest.mark.parametrize("end", [UNREADABLE, LOCKED, DOWNLOAD, OFF])
async def test_a_rebuild_does_not_finish_a_file_on_its_earlier_copy(
    world: World, two_readers: str, end: str, names: str, keep: bool,
) -> None:
    """Two files are saved with the same new content, the second waits for the first, and the first one's run fails. Both have their earlier
    copy. A rebuild of the whole index brings that text back to search, and sends each file for a run of its own."""
    runs = Runs(world, keep=keep)
    own = {who: await _indexed(world, who, text) for who, text in (("first", EARLIER), ("waiting", OWN))}
    if names == "no-checksum":
        for vrid in own.values():
            del world.copies[vrid]["md5_hash"]
    if end != OFF:
        # Its own run began, found the first file at work on the same content, and left it to wait.
        await world.write("waiting", md5Checksum=runs.new_md5, indexingStatus=QUEUED, queuedAtTimestamp=NOW, firstQueuedAt=NOW, indexingAttempts=1)
    await runs.gets_the_new_content("first", end)
    if end == OFF:
        await runs.gets_the_new_content("waiting", OFF)
    ended = {who: (await world.stored(who))["indexingStatus"] for who in own}
    # A download that failed gave no bytes: the run says nothing about the file that waits.
    assert ({who for who, status in ended.items() if status == QUEUED}, COMPLETED in ended.values()) == ({"waiting"} if end == DOWNLOAD else set(), False), ended

    assert await runs.rebuild_vectors("first", "waiting") == ["first", "waiting"]
    for who, vrid in own.items():
        stored = await world.stored(who)
        assert (stored["indexingStatus"] == COMPLETED, stored["virtualRecordId"]) == (False, vrid), f"{who} is finished on its earlier text"
    assert await _read_both(world, two_readers) == (BEFORE, _all_of(OWN)), "the earlier text is found until the new one is there"

    if end in (UNREADABLE, DOWNLOAD):  # the file still fails: it says so, and the next rebuild tries again
        runs.fails, runs.error = end, ERRORS[end] if end == UNREADABLE else None
        await runs.sent_runs_are_handled()
        runs.fails, runs.error = "", None
        for who in own:
            stored = await world.stored(who)
            assert (stored["indexingStatus"], bool(stored["reason"])) == (FAILED, True)
        await runs.rebuild_vectors("first", "waiting")
    await runs.sent_runs_are_handled()
    status = {(await world.stored(who))["indexingStatus"] for who in own}
    if end == OFF:
        assert (status, await _read_both(world, two_readers)) == ({OFF_STATUS}, (BEFORE, _all_of(OWN)))
    else:
        assert (status, await _read_both(world, two_readers)) == ({COMPLETED}, (AFTER, AFTER))


@KEEP
@pytest.mark.parametrize("way_back", ["reindex", "force-reindex"])
@pytest.mark.parametrize("end", [UNREADABLE, DOWNLOAD, LOCKED, OFF, "connector-off"])
async def test_each_rebuild_sends_a_file_that_still_fails_once(world: World, two_readers: str, end: str, way_back: str, keep: bool) -> None:
    """No run sends itself again. The file ends with its reason, the same readers find its earlier text, and a reindex sets it right."""
    runs, drive = Runs(world, keep=keep), world.drives["first"]
    held = await _indexed(world, "first", EARLIER)
    failing = DOWNLOAD if end == "connector-off" else end
    await runs.gets_the_new_content("first", failing)
    runs.handler.producer.send_event.reset_mock()
    if end == "connector-off":
        assert await world.graph.update_node(drive, CollectionNames.APPS.value, {"isActive": False})

    async def found() -> tuple[Any, ...]:
        return *await _read_both(world, two_readers), await _opens(world, two_readers, "first"), await _opens(world, world.reader, "first")

    before = await found()
    if end != "connector-off":
        assert before == (BEFORE, NOWHERE, True, False)
    statuses = {LOCKED: ProgressStatus.PASSWORD_PROTECTED.value, OFF: OFF_STATUS, "connector-off": OFF_STATUS}
    for _ in range(2):
        assert await runs.rebuild_vectors("first") == ["first"]
        assert runs.sent_runs() == [world.ids["first"]]
        parsed = len(runs.during)
        runs.fails, runs.error = failing, ERRORS[failing] if failing in (UNREADABLE, LOCKED) else None
        call = runs.handler.producer.send_event.await_args.kwargs
        runs.handler.producer.send_event.reset_mock()
        await runs.handle(call["event_type"], {**call["payload"], "is_final_failure": True})
        runs.fails, runs.error = "", None
        assert runs.sent_runs() == [], "the run does not send itself again"
        assert len(runs.during) - parsed == (failing in (UNREADABLE, LOCKED))
        stored = await world.stored("first")
        assert (stored["indexingStatus"], stored["virtualRecordId"]) == (statuses.get(end, FAILED), held)
        if end != OFF:
            assert stored["reason"]
        assert await found() == before

    if end == "connector-off":
        assert await world.graph.update_node(drive, CollectionNames.APPS.value, {"isActive": True})
    await runs.reindexed("first", force=way_back == "force-reindex")
    await runs.sent_runs_are_handled()
    assert (await world.stored("first"))["indexingStatus"] == COMPLETED
    assert await found() == (AFTER, NOWHERE, True, False)


async def test_a_rebuild_run_ends_with_an_error_when_the_broker_refuses_the_files_own_run(world: World) -> None:
    """The message of the rebuild is delivered again then: nothing else would send the file."""
    runs = Runs(world, keep=False)
    await _indexed(world, "first", EARLIER)
    await runs.gets_the_new_content("first", UNREADABLE)
    runs.raised.clear()
    runs.handler.producer.send_event.return_value = False
    await runs.rebuild_vectors("first")
    assert [type(error) for error in runs.raised] == [IndexingError]
    assert (await world.stored("first"))["indexingStatus"] != COMPLETED


@KEEP
@pytest.mark.parametrize("names", ["the-others-content", "no-checksum"])
async def test_a_page_is_not_finished_on_a_copy_that_another_page_shares_with_other_content(world: World, names: str, keep: bool) -> None:
    """The checksums of a page and of its copy cannot be compared, and its last run was good. The other holder has other content."""
    runs = Runs(world, keep=keep)
    held = await world.index("waiting", NEW)
    if names == "the-others-content":
        world.copies[held]["md5_hash"] = runs.new_md5
    await world.write("waiting", md5Checksum=runs.new_md5, mimeType="text/html")
    await world.write("first", md5Checksum="c" * 32, mimeType="text/html", virtualRecordId=held, hasIndexedCopy=True, indexingStatus=COMPLETED)
    assert await runs.rebuild_vectors("first", "waiting") == ["first"]
    assert ((await world.stored("first"))["indexingStatus"] == COMPLETED, runs.sent_runs()) == (False, [world.ids["first"]])
    await runs.sent_runs_are_handled()
    first, second = await world.stored("first"), await world.stored("waiting")
    assert (first["indexingStatus"], first["virtualRecordId"] == held, second["virtualRecordId"]) == (COMPLETED, False, held)


async def test_a_rebuild_finishes_a_file_that_is_marked_queued_while_its_message_is_handled(world: World) -> None:
    """The rebuild sends first and marks after: that is no save."""
    runs = Runs(world, keep=False)
    held = await _indexed(world, "first", EARLIER)
    runs.meanwhile = lambda: world.write("first", indexingStatus=QUEUED)
    await runs.rebuild_vectors("first")
    first = await world.stored("first")
    assert (first["indexingStatus"], first["virtualRecordId"], runs.raised, runs.sent_runs()) == (COMPLETED, held, [], [])


@KEEP
@pytest.mark.parametrize("saved", ["checksum", "indexing-off"])
async def test_a_rebuild_does_not_finish_a_file_that_is_saved_while_its_points_are_written(
    world: World, two_readers: str, saved: str, keep: bool,
) -> None:
    """The save sends no message. What it wrote stays; the message of the rebuild is handled again and sends the file for its own run."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    runs.meanwhile = lambda: runs.gets_the_new_content("first", NO_RUN if saved == "checksum" else OFF)
    await runs.rebuild_vectors("first")
    first = await world.stored("first")
    left = OFF_STATUS if saved == "indexing-off" else QUEUED  # the rebuild marks what it has sent
    assert (first["indexingStatus"], first["md5Checksum"], first["virtualRecordId"]) == (left, runs.new_md5, held)
    assert (_names(runs.raised), runs.sent_runs()) == (["RecordSavedMeanwhile"], [])
    assert "was saved during" in runs.raised[0].give_up_label, "at the consumer's limit nothing is written on it"
    await runs.handle(*runs.last)
    assert (await world.stored("first"))["indexingStatus"] == left
    assert (runs.sent_runs(), (await _read_both(world, two_readers))[0]) == ([world.ids["first"]], BEFORE)
    await runs.sent_runs_are_handled()
    ends = (OFF_STATUS, BEFORE) if saved == "indexing-off" else (COMPLETED, AFTER)
    assert ((await world.stored("first"))["indexingStatus"], (await _read_both(world, two_readers))[0]) == ends


@pytest.mark.parametrize("checksum", ["null", "missing"])
async def test_a_rebuild_finishes_a_file_that_has_no_checksum(world: World, checksum: str) -> None:
    """Its revision is the one that was indexed. The write that finishes it asks that the checksum is still what was read: null and no such
    field are the same."""
    runs = Runs(world, keep=False)
    held = await _indexed(world, "first", EARLIER)
    del world.copies[held]["md5_hash"]
    await world.write("first", md5Checksum=None, externalRevisionId="r1", indexedRevisionId="r1")
    if checksum == "missing":
        assert await world.graph.update_node_fields_if(
            world.ids["first"], CollectionNames.RECORDS.value, {}, [Cond("orgId", EQ, world.org)], unset=("md5Checksum",))
    await runs.rebuild_vectors("first")
    first = await world.stored("first")
    assert (first["indexingStatus"], first["virtualRecordId"], runs.raised, runs.sent_runs()) == (COMPLETED, held, [], [])


@pytest.mark.parametrize("meanwhile", ["nothing", OFF_STATUS, "PASSWORD_PROTECTED", QUEUED, "IN_PROGRESS", COMPLETED, "trashed", "gone", "saved"])
async def test_a_rebuild_that_never_finds_what_it_compared_ends_with_a_reason(
    world: World, monkeypatch: pytest.MonkeyPatch, meanwhile: str,
) -> None:
    """Each round is handed back and leaves the record as it is. The consumer gives up at its limit
    (``test_rebuild_handback``): the file is FAILED only when it still waits as the rebuild left it."""
    runs = Runs(world, keep=False)
    await _indexed(world, "first", EARLIER)
    write = world.graph.update_node_fields_if

    async def never(key: str, collection: str, updates: dict[str, Any], conditions: Any, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        if any(c.field == "md5Checksum" for c in conditions):
            conditions = [*conditions, Cond("orgId", EQ, "no such organisation")]
        return await write(key, collection, updates, conditions, *args, **kwargs)

    monkeypatch.setattr(world.graph, "update_node_fields_if", never)
    await runs.rebuild_vectors("first")
    for _ in range(2):
        assert runs.raised, "the rebuild did not notice"
        await runs.handle(*runs.last)
    assert (_names(runs.raised), runs.sent_runs()) == (["RecordSavedMeanwhile"] * 3, [])
    from app.services.messaging.rebuild_handback import (
        NOT_RECORDED_LABEL,
        RecordSavedMeanwhile,
    )

    assert {error.give_up_label for error in runs.raised} == {NOT_RECORDED_LABEL}
    assert (await world.stored("first"))["indexingStatus"] == QUEUED
    key, records = world.ids["first"], CollectionNames.RECORDS.value
    if meanwhile == "gone":
        assert await world.graph.delete_nodes([key], records)
    elif meanwhile == "trashed":
        await world.write("first", isDeleted=True)
    elif meanwhile == "saved":  # in the last round: what the consumer gives up with says so
        runs.raised.append(RecordSavedMeanwhile(key, changed=True))
    elif meanwhile not in ("nothing", QUEUED):
        await world.write("first", indexingStatus=meanwhile)
    if meanwhile == QUEUED:  # as it is once the rebuild has marked what it sent
        await world.write("first", indexingStatus=QUEUED)
    before = await world.graph.get_document(key, records)
    event_type, payload = runs.last
    await runs.handler.on_message_abandoned(
        StreamMessage(eventType=event_type, payload=payload), reason=backstop_give_up_reason(runs.raised[-1], 3, 3), attempts=3,
        user_reason=RecordSavedMeanwhile.give_up_user_reason)
    after = await world.graph.get_document(key, records)
    if meanwhile in ("nothing", QUEUED):
        assert (after["indexingStatus"], after["reason"]) == (FAILED, RecordSavedMeanwhile.give_up_user_reason)
    else:
        assert after == before


@KEEP
async def test_a_file_saved_right_before_a_rebuild_is_given_up_is_indexed_by_its_own_run(world: World, two_readers: str, keep: bool) -> None:
    """The save came after the last round, so the file reads FAILED, until the message of the save is handled."""
    from app.services.messaging.rebuild_handback import RecordSavedMeanwhile

    runs = Runs(world, keep=keep)
    await _indexed(world, "first", EARLIER)
    await runs.rebuild_vectors("first")
    key, stored = world.ids["first"], await world.stored("first")
    await world.write("first", md5Checksum=runs.new_md5, indexingStatus=QUEUED)
    await runs.handler.on_message_abandoned(
        StreamMessage(eventType=EventTypes.REINDEX_RECORD.value, payload={"recordId": key, "orgId": world.org, "vectorDbOnly": True}),
        reason=backstop_give_up_reason(RecordSavedMeanwhile(key, changed=False), 3, 3), attempts=3,
        user_reason=RecordSavedMeanwhile.give_up_user_reason)
    assert (await world.stored("first"))["indexingStatus"] == FAILED
    await runs.handle(EventTypes.UPDATE_RECORD.value, {
        "recordId": key, "orgId": world.org, "recordName": "first.txt", "mimeType": "text/plain", "extension": "txt", "recordType": "FILE",
        "connectorName": stored["connectorName"], "connectorId": world.drives["first"], "origin": stored["origin"], "version": 2,
        "virtualRecordId": stored["virtualRecordId"], "is_final_failure": True,
    })
    assert ((await world.stored("first"))["indexingStatus"], (await _read_both(world, two_readers))[0], runs.raised) == (COMPLETED, AFTER, [])


def _busy_once(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """The next hand-over finds the id held by another record. Empty after that."""
    guard, busy = duplicates.guard_virtual_record, [True]

    def held(run: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if busy and run.startswith("promote:"):
            busy.pop()
            raise VirtualRecordBusy("held by another record")
        return guard(run, *args, **kwargs)

    monkeypatch.setattr(duplicates, "guard_virtual_record", held)
    return busy


async def _files_wait(world: World, runs: Runs, count: int) -> list[str]:
    """The first file got the new content, and ``count`` files with the same content wait for its run."""
    await _indexed(world, "first", EARLIER)
    names = ["waiting", *(f"more-{n}" for n in range(1, count))]
    for name in names[1:]:
        await _add_file(world, name)
    for name in names:
        await world.write(name, md5Checksum=runs.new_md5, indexingStatus=QUEUED, queuedAtTimestamp=NOW)
    return names


async def _run_of_the_first(world: World, runs: Runs, message: str = "new") -> None:
    if message == "update":
        await runs.gets_the_new_content("first")
        return
    await world.write("first", md5Checksum=runs.new_md5, indexingStatus=QUEUED)
    await runs.own_message("first")


async def _sweep(world: World, runs: Runs) -> None:
    """The recovery sweep of the indexing service, which runs every minute and sends what has waited for an hour."""
    from app.indexing_main import _republish_stranded_records

    async def run_coordination(call: Any) -> Any:  # noqa: ANN401
        return await call

    await _republish_stranded_records(
        graph_provider=world.graph, logger=logger, producer=runs.handler.producer, run_coordination=run_coordination, concurrency_manager=None,
        page_size=50, org_id=world.org)


async def _all_share_the_copy_of_the_first(world: World, names: list[str]) -> None:
    files = [await world.stored(who) for who in ("first", *names)]
    assert [f["indexingStatus"] for f in files] == [COMPLETED] * len(files)
    assert len({f["virtualRecordId"] for f in files}) == 1


@KEEP
@pytest.mark.parametrize("message", ["new", "update"])
async def test_the_waiting_files_get_the_result_after_the_hand_over_found_the_id_busy(
    world: World, monkeypatch: pytest.MonkeyPatch, message: str, keep: bool,
) -> None:
    """The first file is finished then, and its message is done. The next of the ten is sent, finds the finished file, and hands its result
    to the rest: the content is read once."""
    runs = Runs(world, keep=keep)
    names, busy = await _files_wait(world, runs, 10), _busy_once(monkeypatch)
    await _run_of_the_first(world, runs, message)
    assert (busy, runs.raised, len(runs.sent_runs())) == ([], [], 1)
    assert [(await world.stored(who))["indexingStatus"] for who in ("first", *names)] == [COMPLETED, *[QUEUED] * 10]
    await runs.sent_runs_are_handled()
    await _all_share_the_copy_of_the_first(world, names)
    assert len(runs.during) == 1
    assert await world.reads() == AFTER


@pytest.mark.parametrize("meanwhile", ["deleted", "saved-again"])
async def test_the_sweep_sends_the_waiting_files_when_the_next_one_no_longer_waits_with_them(
    world: World, monkeypatch: pytest.MonkeyPatch, meanwhile: str,
) -> None:
    """The one that was sent hands nothing over: it is deleted, or has other content now."""
    runs = Runs(world, keep=True)
    names, _ = await _files_wait(world, runs, 4), _busy_once(monkeypatch)
    await _run_of_the_first(world, runs)
    [sent] = runs.sent_runs()
    gone = next(name for name in names if world.ids[name] == sent)
    names.remove(gone)
    if meanwhile == "deleted":
        await world.write(gone, isDeleted=True)
    else:
        runs.content = f"{WORDS[OWN]} saved again"
        await world.write(gone, md5Checksum=hashlib.md5(runs.content.encode()).hexdigest())
    deleted = await world.stored(gone)
    await runs.sent_runs_are_handled()
    if meanwhile == "deleted":
        assert (await world.stored(gone), len(runs.during), runs.raised) == (deleted, 1, []), "its message is dropped: no parse, no write"
    runs.content = NEW_TEXT
    assert [(await world.stored(who))["indexingStatus"] for who in names] == [QUEUED] * 3
    await _sweep(world, runs)
    sent_now = {who for who, key in world.ids.items() if key in runs.sent_runs()}
    assert (set(names) <= sent_now, sent_now - {*names, gone}) == (True, set()), sent_now
    deleted = await world.stored(gone)
    await runs.sent_runs_are_handled()
    if meanwhile == "deleted":
        assert (await world.stored(gone), runs.raised) == (deleted, []), "its second message is dropped as well"
    await _all_share_the_copy_of_the_first(world, names)
    assert len(runs.during) == (1 if meanwhile == "deleted" else 2), "the saved one is read for its own content"
    if meanwhile == "saved-again":
        other, first = await world.stored(gone), await world.stored("first")
        assert (other["indexingStatus"], other["virtualRecordId"] == first["virtualRecordId"]) == (COMPLETED, False)


@pytest.mark.parametrize("meanwhile", ["deleted", "saved-again"])
async def test_without_the_sweep_every_waiting_file_is_sent(world: World, monkeypatch: pytest.MonkeyPatch, meanwhile: str) -> None:
    """Nothing would send the rest later, should the next one be deleted or have other content by then. Still one read of the shared content."""
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "0")
    runs, saved = Runs(world, keep=True), f"{WORDS[OWN]} saved again"
    names, _ = await _files_wait(world, runs, 4), _busy_once(monkeypatch)
    await _run_of_the_first(world, runs)
    sent = runs.sent_runs()
    gone = next(name for name in names if world.ids[name] == sent[0])
    if meanwhile == "deleted":
        await world.write(gone, isDeleted=True)
    else:
        await world.write(gone, md5Checksum=hashlib.md5(saved.encode()).hexdigest())
    calls = [call.kwargs for call in runs.handler.producer.send_event.await_args_list]
    runs.handler.producer.send_event.reset_mock()
    for call in calls:
        runs.content = saved if call["payload"]["recordId"] == world.ids[gone] else NEW_TEXT
        await runs.handle(call["event_type"], {**call["payload"], "is_final_failure": True})
    await runs.sent_runs_are_handled()
    await _all_share_the_copy_of_the_first(world, [name for name in names if name != gone])
    assert (sorted(sent), runs.raised) == (sorted(world.ids[name] for name in names), [])
    assert len(runs.during) == (1 if meanwhile == "deleted" else 2), "the saved one is read for its own content"


@pytest.mark.parametrize("sweep", [True, False], ids=["sweep-on", "sweep-off"])
async def test_the_waiting_files_are_not_lost_when_the_finished_files_copy_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch, sweep: bool,
) -> None:
    """The release is tried again until the consumer gives up. The first file stays finished. The sweep sends the others later; where it is
    switched off they read FAILED with a reason."""
    runs = Runs(world, keep=True)
    names = await _files_wait(world, runs, 3)
    if not sweep:
        monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "0")
    store = runs.handler.event_processor.sink_orchestrator.blob_storage
    read = store.get_record_from_storage

    async def storage_goes_down() -> None:
        store.get_record_from_storage = AsyncMock(side_effect=ConnectionError("storage down"))

    runs.moments["stored"] = storage_goes_down
    await _run_of_the_first(world, runs)
    await runs.handle(*runs.last)
    assert _names(runs.raised) == ["IndexingError"] * 2
    first = await world.stored("first")
    assert (first["indexingStatus"], [(await world.stored(who))["indexingStatus"] for who in names]) == (COMPLETED, [QUEUED] * 3)
    event_type, payload = runs.last
    await runs.handler.on_message_abandoned(
        StreamMessage(eventType=event_type, payload=payload), reason="attempts used up", attempts=3)
    files = [await world.stored(who) for who in names]
    assert await world.stored("first") == first
    if not sweep:
        assert [(f["indexingStatus"], f["reason"]) for f in files] == [(FAILED, RETRIES_EXHAUSTED)] * 3
        return
    assert [f["indexingStatus"] for f in files] == [QUEUED] * 3
    store.get_record_from_storage = read
    await _sweep(world, runs)
    await runs.sent_runs_are_handled()
    await _all_share_the_copy_of_the_first(world, names)
    assert len(runs.during) == 1


async def test_the_waiting_files_go_on_when_the_process_ends_before_the_next_one_is_sent(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first file is finished, its message is still open. It comes again, and the result is handed over without another read."""
    runs = Runs(world, keep=True)
    names, _ = await _files_wait(world, runs, 3), _busy_once(monkeypatch)
    send = runs.handler.producer.send_event
    send.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await _run_of_the_first(world, runs)
    assert [(await world.stored(who))["indexingStatus"] for who in ("first", *names)] == [COMPLETED, *[QUEUED] * 3]
    send.side_effect = None
    send.reset_mock()
    await runs.own_message("first")
    await _all_share_the_copy_of_the_first(world, names)
    assert (len(runs.during), runs.sent_runs()) == (1, [])


@pytest.mark.parametrize("sweep", [True, False], ids=["sweep-on", "sweep-off"])
@pytest.mark.parametrize("answer", ["error", "refusal"])
async def test_the_waiting_files_are_not_lost_when_the_next_one_cannot_be_sent(
    world: World, monkeypatch: pytest.MonkeyPatch, answer: str, sweep: bool,
) -> None:
    """The recovery sweep sends them later. Where it is switched off they read FAILED at once, and a reindex sets them right."""
    runs = Runs(world, keep=True)
    names, _ = await _files_wait(world, runs, 3), _busy_once(monkeypatch)
    if not sweep:
        monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "0")
    send = runs.handler.producer.send_event
    send.side_effect, send.return_value = (ConnectionError("broker down") if answer == "error" else None), False
    await _run_of_the_first(world, runs)
    assert ((await world.stored("first"))["indexingStatus"], runs.raised) == (COMPLETED, [])
    assert [(await world.stored(who))["indexingStatus"] for who in names] == [QUEUED if sweep else FAILED] * 3
    send.side_effect, send.return_value = None, True
    send.reset_mock()
    if sweep:
        await _sweep(world, runs)
        assert sorted(runs.sent_runs()) == sorted(world.ids[who] for who in names)
        await runs.sent_runs_are_handled()
        await _all_share_the_copy_of_the_first(world, names)
        assert len(runs.during) == 1


@KEEP
async def test_a_page_saved_by_a_sync_alone_waits_for_its_update(world: World, two_readers: str, keep: bool) -> None:
    """The checksum of a page is of its cleaned text, the source's is of the bytes: a rebuild cannot tell that they are of two contents."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    await world.write("first", mimeType="text/html")
    await runs.gets_the_new_content("first", NO_RUN)
    await runs.rebuild_vectors("first")
    stored = await world.stored("first")
    assert (stored["indexingStatus"], stored["virtualRecordId"], runs.sent_runs()) == (COMPLETED, held, [])
    assert (await _read_both(world, two_readers))[0] == BEFORE
    await runs.gets_the_new_content("first")
    assert (await _read_both(world, two_readers))[0] == AFTER


@KEEP
@pytest.mark.parametrize("arrives", ["meanwhile", "after"])
@pytest.mark.parametrize("moment", ["parse", "stored"])
async def test_a_file_that_waits_for_a_run_on_earlier_content_is_indexed_itself(
    world: World, two_readers: str, moment: str, arrives: str, keep: bool,
) -> None:
    """No failure and no rebuild: a sync saves the new checksum while the first file's run is at work on the earlier content. The second file
    comes at the same moment and waits, or after that run has ended."""
    runs = Runs(world, keep=keep)
    runs.content = WORDS[EARLIER].encode()
    waited = []

    async def both_are_saved() -> None:
        runs.content = NEW_TEXT
        await runs.gets_the_new_content("first", NO_RUN)
        if arrives == "meanwhile":
            await runs.gets_the_new_content("waiting")
            waited.append((await world.stored("waiting"))["indexingStatus"])

    runs.moments[moment] = both_are_saved
    await runs.saved("first")
    assert not runs.moments
    assert waited == ([QUEUED] if arrives == "meanwhile" else []), "the second file waits for the first one"
    first = await world.stored("first")
    assert (first["indexingStatus"], first["md5Checksum"]) == (COMPLETED, runs.new_md5)
    if arrives == "after":
        await runs.gets_the_new_content("waiting")
    await runs.sent_runs_are_handled()

    stored = await world.stored("waiting")
    assert await _read_both(world, two_readers) == (BEFORE, AFTER)
    assert (stored["indexingStatus"], stored["virtualRecordId"] == first["virtualRecordId"]) == (COMPLETED, False)
    assert world.copies[first["virtualRecordId"]]["md5_hash"] != runs.new_md5, "the copy names the content it is of"

    # The first file's own content update comes last, and does not take its earlier copy back.
    await runs.gets_the_new_content("first")
    await runs.sent_runs_are_handled()
    assert await _read_both(world, two_readers) == (AFTER, AFTER)


@KEEP
async def test_a_file_still_shares_a_finished_files_copy_of_its_content(world: World, two_readers: str, keep: bool) -> None:
    """The control: no second parse, also when the source sent the checksum in another form or none. Each reader gets the text through the
    file they have, and does not open the other one."""
    for sends in ("md5", "base64", "none"):
        runs = Runs(world, keep=keep, sends=sends)
        await _indexed(world, "first", EARLIER)
        await _indexed(world, "waiting", OWN)
        await runs.gets_the_new_content("first")
        parsed = len(runs.during)
        await runs.gets_the_new_content("waiting")
        first, stored = await world.stored("first"), await world.stored("waiting")
        assert (stored["indexingStatus"], stored["virtualRecordId"], len(runs.during)) == (COMPLETED, first["virtualRecordId"], parsed), sends
        assert await _read_both(world, two_readers) == (AFTER, AFTER)
        opens = {(reader, who): await _opens(world, reader, who) for reader in (two_readers, world.reader) for who in world.ids}
        assert opens == {(two_readers, "first"): True, (two_readers, "waiting"): False, (world.reader, "first"): False, (world.reader, "waiting"): True}


#: The same page twice, as the source sends it. Its checksum is of the cleaned text, so the bytes may differ.
PAGES = {
    "html": ("text/html", b"<html><script>run(%d)</script><p id='p%d'>" + WORDS[NEW].encode() + b"</p></html>"),
    "json": ("application/json", b'{"version": %d, "seen": %d, "blocks": [{"data": "' + WORDS[NEW].encode() + b'"}]}'),
}


@KEEP
@pytest.mark.parametrize("saved_again", [False, True], ids=["as-indexed", "raw-checksum-saved-again"])
@pytest.mark.parametrize("page", list(PAGES))
async def test_equal_pages_cost_what_they_did(world: World, page: str, saved_again: bool, keep: bool) -> None:
    """The control: the copy names the md5 of the cleaned text, so equal pages are parsed once, also by a rebuild. When a sync saved the md5 of
    the raw bytes again, the second page finds no duplicate after a rebuild and is parsed once more: as without the question."""
    raw = PAGES[page][1]
    runs = Runs(world, keep=keep)
    events = runs.handler.event_processor
    clean = events._normalize_content_for_dedup
    # The files of the world are read as text; only their checksum is taken as the checksum of such a page.
    events._normalize_content_for_dedup = lambda content, record_type=None, mime_type=None: clean(  # type: ignore[method-assign]
        content=content, record_type=record_type, mime_type=PAGES[page][0])
    for number, who in enumerate(("first", "waiting")):
        runs.content = raw % (number, number)
        await world.write(who, mimeType=PAGES[page][0], md5Checksum=hashlib.md5(runs.content).hexdigest())
        await runs.saved(who)
    first, second = await world.stored("first"), await world.stored("waiting")
    assert first["virtualRecordId"] == second["virtualRecordId"]
    assert first["md5Checksum"] == second["md5Checksum"] != hashlib.md5(runs.content).hexdigest()
    assert (second["indexingStatus"], len(runs.during)) == (COMPLETED, 1), "one parse for both"

    if saved_again:
        for who in ("first", "waiting"):
            await runs.sync_saves(who, hashlib.md5(runs.content).hexdigest())
    await _rebuilt_and_swept(world, runs, first["virtualRecordId"])
    assert len(runs.during) == (2 if saved_again else 1)
    assert await world.reads() == AFTER


async def _rebuilt_and_swept(world: World, runs: Runs, shared: str) -> None:
    """A rebuild sends one of the files that share a copy. The other one is sent by the recovery sweep, after the first has ended."""
    assert await runs.rebuild_vectors("first", "waiting") == ["first"]
    first, second = await world.stored("first"), await world.stored("waiting")
    assert (first["indexingStatus"], first["virtualRecordId"]) == (COMPLETED, shared)
    assert (second["indexingStatus"], second["virtualRecordId"]) == (ProgressStatus.NOT_STARTED.value, shared)
    await runs.own_message("waiting")
    assert (await world.stored("waiting"))["indexingStatus"] == COMPLETED


#: The kinds whose checksum is taken of cleaned text, as record type and mime type: a file's own and its stored copy's are not compared.
CLEANED = {
    "html": ("FILE", "text/html"), "json": ("FILE", "application/json"), "confluence-page": ("CONFLUENCE_PAGE", "text/html"),
    "comment": ("COMMENT", "text/html"),
}


@KEEP
@pytest.mark.parametrize("names", ["the-earlier-content", "no-checksum"])
@pytest.mark.parametrize("other", ["alone", "shared"])
@pytest.mark.parametrize("kind", list(CLEANED))
async def test_a_force_reindex_replaces_a_stored_copy_of_other_content(
    world: World, two_readers: str, kind: str, other: str, names: str, keep: bool,
) -> None:
    """The file is finished, and its stored copy is of other content, alone on it or together with a file that has that content. A Force
    reindex reads the source again, and its reader gets the file's own text everywhere. The other file keeps its copy."""
    runs = Runs(world, keep=keep)
    events, (record_type, mime_type) = runs.handler.event_processor, CLEANED[kind]
    clean = events._normalize_content_for_dedup
    # The files of the world are read as text; only their checksum is taken as the checksum of such a file.
    events._normalize_content_for_dedup = lambda content, **_: clean(content=content, record_type=record_type, mime_type=mime_type)  # type: ignore[method-assign]
    runs.content = PAGES["json" if kind == "json" else "html"][1] % (1, 1)
    held = await _indexed(world, "waiting", EARLIER)
    theirs = (await world.stored("waiting"))["md5Checksum"]
    if names == "no-checksum":
        world.copies[held].pop("md5_hash")
    await world.write("first", mimeType=mime_type, md5Checksum=events._hash_for_dedup(runs.content), virtualRecordId=held, hasIndexedCopy=True, indexingStatus=COMPLETED)
    if other == "alone":
        await _indexed(world, "waiting", EARLIER)
        await world.write("waiting", md5Checksum=theirs)
        await world.write_points("first", held, EARLIER)
    else:
        await world.write_points("waiting", held, EARLIER, shared_with=["first"])
    assert await _read_both(world, two_readers) == (BEFORE, BEFORE)

    await runs.reindexed("first", force=True)
    assert not runs.raised
    first, second = await world.stored("first"), await world.stored("waiting")
    assert (first["indexingStatus"], runs.source_reads, len(runs.during)) == (COMPLETED, 1, 1)
    assert world.copies[first["virtualRecordId"]]["md5_hash"] == first["md5Checksum"]
    got = await _read_both(world, two_readers)
    assert got == (AFTER, BEFORE), f"{got}; {await world.holds(held)}; stored: {_text_of(world, first['virtualRecordId'])}"
    assert second["indexingStatus"] == COMPLETED
    assert (second["virtualRecordId"] == held) == (other == "shared")


@KEEP
async def test_a_copy_that_names_no_checksum_is_not_shared_with_another_file(world: World, keep: bool) -> None:
    """Stored by an earlier release. The next file with these bytes is indexed itself; the one after it shares that copy."""
    runs = Runs(world, keep=keep)
    old = await world.index("first", NEW)
    await world.write("first", md5Checksum=runs.new_md5)
    await runs.gets_the_new_content("waiting")
    second = await world.stored("waiting")
    assert (second["indexingStatus"], second["virtualRecordId"] == old, len(runs.during)) == (COMPLETED, False, 1)

    await _add_file(world, "third")
    events = runs.handler.event_processor
    find = events._find_duplicate_records

    async def the_old_one_first(**kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        found = await find(**kwargs)
        assert len(found) == 2
        return sorted(found, key=lambda r: r["virtualRecordId"] != old)

    with patch.object(events, "_find_duplicate_records", the_old_one_first):
        await runs.gets_the_new_content("third")
    third = await world.stored("third")
    assert (third["indexingStatus"], third["virtualRecordId"], len(runs.during)) == (COMPLETED, second["virtualRecordId"], 1)


@pytest.mark.parametrize("names", ["this-content", "no-checksum"])
async def test_what_a_rebuild_costs_for_files_that_share_a_copy(world: World, names: str) -> None:
    """Nothing when the copy names its content. One run, once, when it names no checksum: the second file then has a copy of its own."""
    runs = Runs(world, keep=True)
    shared = await world.index("first", NEW)
    if names == "this-content":
        world.copies[shared]["md5_hash"] = runs.new_md5
    await world.write("first", md5Checksum=runs.new_md5)
    await world.write("waiting", md5Checksum=runs.new_md5, virtualRecordId=shared, hasIndexedCopy=True, indexingStatus=COMPLETED)
    await _rebuilt_and_swept(world, runs, shared)
    own = (await world.stored("waiting"))["virtualRecordId"]
    assert (own == shared, len(runs.during)) == ((True, 0) if names == "this-content" else (False, 1))
    assert await world.reads() == AFTER
    if names == "no-checksum":
        assert await runs.rebuild_vectors("first", "waiting") == ["first", "waiting"]
        assert len(runs.during) == 1, "not again"


@KEEP
@pytest.mark.parametrize("handled", ["rebuild-first", "own-message-first"])
async def test_a_reset_file_with_new_content_leaves_the_shared_copy_in_either_order(
    world: World, two_readers: str, handled: str, keep: bool,
) -> None:
    """A rebuild sends the first file and resets the second one, which shares its copy. A sync saves new content on the second one, and its
    own message is handled before or after the rebuild's message."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    earlier = (await world.stored("first"))["md5Checksum"]
    await world.write("waiting", md5Checksum=earlier, virtualRecordId=held, hasIndexedCopy=True, indexingStatus=COMPLETED)
    sent: list[tuple[str, dict[str, Any]]] = []
    handle = runs.handle

    async def kept_in_the_queue(event_type: str, payload: dict[str, Any]) -> None:
        sent.append((event_type, payload))

    runs.handle = kept_in_the_queue  # type: ignore[method-assign]
    assert await runs.rebuild_vectors("first", "waiting") == ["first"]
    runs.handle = handle  # type: ignore[method-assign]
    await runs.sync_saves("waiting", runs.new_md5)

    if handled == "own-message-first":
        await runs.own_message("waiting")
    for message in sent:
        await runs.handle(*message)
    if handled == "rebuild-first":
        await runs.own_message("waiting")

    assert await _read_both(world, two_readers) == (BEFORE, AFTER)
    first, second = await world.stored("first"), await world.stored("waiting")
    assert (first["indexingStatus"], first["virtualRecordId"], world.copies[held]["md5_hash"]) == (COMPLETED, held, earlier)
    assert (second["indexingStatus"], second["virtualRecordId"] == held) == (COMPLETED, False)


@KEEP
@pytest.mark.parametrize("joins", ["before-the-write", "at-the-write"])
async def test_a_run_does_not_write_over_a_copy_that_another_file_took_while_it_was_parsed(
    world: World, two_readers: str, joins: str, keep: bool,
) -> None:
    """The first file alone holds the copy when its run chooses the id. The second one takes that copy while the first is parsed: before the
    write looks at the holders, or it has the guard then and names the id a moment later."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    earlier = (await world.stored("first"))["md5Checksum"]
    await runs.sync_saves("first", runs.new_md5)
    await world.write("first", indexingStatus=ProgressStatus.NOT_STARTED.value)
    joining: list[asyncio.Task[None]] = []

    async def second_joins(guarded: asyncio.Event) -> None:
        async with guard_virtual_record("dedup:second", world.org, held):
            guarded.set()
            if joins == "at-the-write":
                await asyncio.sleep(0.5)
            await world.write("waiting", md5Checksum=earlier, virtualRecordId=held, hasIndexedCopy=True, indexingStatus=COMPLETED)

    async def meanwhile() -> None:
        guarded = asyncio.Event()
        joining.append(asyncio.create_task(second_joins(guarded), context=contextvars.copy_context()))
        await (joining[0] if joins == "before-the-write" else guarded.wait())

    runs.moments["parse"] = meanwhile
    await runs.own_message("first")
    assert joining, "the second file joined while the first was parsed"
    await joining[0]
    taken = world.copies[held]["md5_hash"]
    await runs.own_message("first")  # the message that was handed back
    assert (await _read_both(world, two_readers)) == (AFTER, BEFORE)
    assert taken == earlier, "the copy is as the second file took it"
    first, second = await world.stored("first"), await world.stored("waiting")
    assert (first["indexingStatus"], first["virtualRecordId"] == held) == (COMPLETED, False)
    assert (second["indexingStatus"], second["virtualRecordId"]) == (COMPLETED, held)


#: Text that a parser reads and finds nothing in.
NOTHING_TO_INDEX = b"[a]: http://example.com\n"


@KEEP
@pytest.mark.parametrize("run", ["own-message", "reindex", "force-reindex", "emptied", "emptied-with-block-list"])
async def test_a_run_does_not_write_over_a_copy_that_a_file_is_attaching_to(
    world: World, two_readers: str, run: str, keep: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second file has looked at the first one's finished copy and holds its guard, and has not named it yet. The first file is saved with
    new content, and its run asks who holds the copy. It gets no answer while the guard is held, so its message is handed back before anything
    is parsed or written, and the consumer counts no attempt. Then the second file names the copy, and the message handled again gives the first file a copy of its own.
    Both runs are the product's; only their order is held."""
    monkeypatch.setenv("INDEXING_RECORD_LEASE_WAIT_SECONDS", "1")
    runs = Runs(world, keep=keep)
    events, emptied = runs.handler.event_processor, run.startswith("emptied")
    if run == "emptied-with-block-list":
        runs.sink.blob_storage.get_reconciliation_metadata = AsyncMock(return_value=ReconciliationMetadata().to_dict())
    old_text = WORDS[EARLIER].encode()
    earlier = events._hash_for_dedup(old_text, "FILE", "text/plain")
    held = await world.index("first", EARLIER)
    await world.write("first", md5Checksum=earlier)
    world.copies[held]["md5_hash"] = earlier
    await world.write("waiting", md5Checksum=earlier, indexingStatus=QUEUED)
    looked, names_it = asyncio.Event(), asyncio.Event()
    copy_edges = events._copy_twin_edges

    async def copied(twin: Any, doc: dict[str, Any]) -> None:  # noqa: ANN401
        if doc.get("_key", doc.get("id")) == world.ids["waiting"] and not looked.is_set():
            looked.set()
            await names_it.wait()
        await copy_edges(twin, doc)

    events._copy_twin_edges = copied  # type: ignore[method-assign]
    runs.content = old_text
    joining = asyncio.create_task(runs.own_message("waiting"), context=contextvars.copy_context())
    await asyncio.wait_for(looked.wait(), 30)

    parsed, record = AsyncMock(), f"{CollectionNames.RECORDS.value}/{world.ids['first']}"

    async def stored_now() -> tuple[Any, ...]:
        """The row of the first file without what the start of a run writes, who has access to it, its copy, and the points."""
        row = {k: v for k, v in (await world.stored("first")).items() if k not in STARTED}
        if row.pop("_rev", None):  # ArangoDB: new with each write; and there a field that was cleared stays as a null
            row = {k: v for k, v in row.items() if v is not None}
        flt = await world.vectors.filter_collection(must={"orgId": world.org})
        points = (await world.vectors.scroll(collection_name=world.collection, scroll_filter=flt, limit=100)).points
        access = [
            sorted(repr(sorted(edge.items(), key=str)) for edge in await read(raise_on_error=True)) for read in (
                functools.partial(world.graph.get_edges_to_node, record, CollectionNames.PERMISSION.value),
                functools.partial(world.graph.get_edges_from_node, record, CollectionNames.INHERIT_PERMISSIONS.value),
            )
        ]
        assert any(access), "somebody has access to the first file"
        return row, access, copy.deepcopy(world.copies), sorted((str(point.id), repr(point.payload)) for point in points)

    async def first_runs() -> None:
        await (runs.own_message("first") if run == "own-message" else runs.reindexed("first", force=run == "force-reindex"))

    runs.content = NOTHING_TO_INDEX if emptied else NEW_TEXT
    await runs.sync_saves("first", events._hash_for_dedup(runs.content, "FILE", "text/plain"))
    await world.write("first", indexingStatus=ProgressStatus.NOT_STARTED.value)
    runs.moments["parse"] = parsed
    before, sent = await stored_now(), get_epoch_timestamp_in_ms()
    assert not any(before[0].get(k) for k in WAITS_AGAIN), "the file has not waited in line before"
    try:
        await asyncio.wait_for(first_runs(), 60)
        after, handed_back = await stored_now(), await world.stored("first")
        parsed.assert_not_awaited()
    finally:
        names_it.set()
        await asyncio.wait_for(joining, 60)
    assert _names(runs.raised) == ["VirtualRecordBusy"], "the message is handed back while the second file is attaching"
    assert isinstance(runs.raised[0], RequeueWithoutAttempt), "and the consumer counts no attempt against the message"
    # The delivery is over, so the row says that the file waits again; a row left in progress would count as a run for good.
    wait = {k: after[0].pop(k, None) for k in WAITS_AGAIN}
    assert (handed_back["indexingStatus"], wait["reason"], wait["indexingAttempts"]) == (QUEUED, RETRY_SCHEDULED, 1)
    assert sent <= wait["firstQueuedAt"] <= wait["queuedAtTimestamp"]
    for k in WAITS_AGAIN:
        before[0].pop(k, None)
    assert after == before, "nothing else of the first file is changed"
    assert (await world.stored("waiting"))["virtualRecordId"] == held, "the second file took the copy"
    points = (await world.holds(held))[1]
    await first_runs()  # the message that was handed back
    parsed.assert_awaited_once()
    assert len(runs.raised) == 1, f"it is taken this time: {_names(runs.raised)}"
    got = await _read_both(world, two_readers)
    assert got == (NOWHERE if emptied else AFTER, BEFORE), f"{got}; {points} points after the first delivery; {_names(runs.raised)}"
    first = await world.stored("first")
    ended = first["indexingStatus"], first["virtualRecordId"] == held
    assert ended == (ProgressStatus.EMPTY.value if emptied else COMPLETED, False), ended


async def test_the_points_stay_when_the_other_files_cannot_be_read(world: World, two_readers: str) -> None:
    """Three files with one content share a copy whose stored content is lost. The question who else holds it fails once, before the run
    removes the points: they stay, and the message handled again rebuilds the copy for all."""
    runs = Runs(world, keep=False)
    held = await _indexed(world, "first", NEW)
    await _add_file(world, "third")
    for who in ("first", "waiting", "third"):
        await world.write(who, md5Checksum=runs.new_md5, virtualRecordId=held, hasIndexedCopy=True, indexingStatus=COMPLETED)
    world.copies.pop(held)
    before, ask, failed = (await world.holds(held))[1], world.graph.get_nodes_by_filters, []

    async def fails_once(collection: str, filters: dict[str, Any], *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if not failed and filters == {"virtualRecordId": held}:
            failed.append((await world.holds(held))[1])
            raise IndexingError("the graph does not answer")
        return await ask(collection, filters, *args, **kwargs)

    async def from_now_on() -> None:
        world.graph.get_nodes_by_filters = fails_once

    runs.moments["parse"] = from_now_on
    try:
        await runs.gets_the_new_content("waiting")
    finally:
        world.graph.__dict__.pop("get_nodes_by_filters", None)
    assert failed == [before], f"{failed} points when it is asked first, {before} before the run"
    assert (await world.holds(held))[1] == before > 0, "the points stay"
    assert runs.raised, "the message is handled again"
    await runs.gets_the_new_content("waiting")
    assert await _read_both(world, two_readers) == (AFTER, AFTER)


@KEEP
@pytest.mark.parametrize("first_has", ["this-content", "other-content", "no-checksum", "other-content-meanwhile"])
async def test_a_lost_copy_is_written_in_place_only_when_all_its_files_have_this_content(
    world: World, two_readers: str, first_has: str, keep: bool,
) -> None:
    """Three files share a copy whose stored content is lost. The second and the third have the same content; the first one may have other."""
    runs = Runs(world, keep=keep)
    in_place, other = first_has == "this-content", "f" * 32
    held = await _indexed(world, "first", NEW if in_place else EARLIER)
    await _add_file(world, "third")
    for who in ("waiting", "third"):
        await world.write(who, md5Checksum=runs.new_md5, virtualRecordId=held, hasIndexedCopy=True, indexingStatus=COMPLETED)
    if first_has in ("this-content", "other-content-meanwhile"):
        await world.write("first", md5Checksum=runs.new_md5)
    if first_has == "no-checksum":
        await world.write("first", md5Checksum=None)

    async def meanwhile() -> None:
        await runs.sync_saves("first", other)

    lost = world.copies.pop(held)
    if first_has == "other-content-meanwhile":
        runs.moments["parse"] = meanwhile
    await runs.gets_the_new_content("waiting")
    assert not runs.moments
    written = held in world.copies
    if first_has == "other-content-meanwhile":
        await runs.gets_the_new_content("waiting")  # the message that was handed back
    written = written or held in world.copies
    if not written:
        world.copies[held] = lost
    got = await _read_both(world, two_readers)
    assert got == (AFTER if in_place else BEFORE, AFTER), f"{got}; {(await world.holds(held))[1]} points on the shared copy"
    second = await world.stored("waiting")
    assert (second["indexingStatus"], second["virtualRecordId"] == held, written) == (COMPLETED, in_place, in_place)


@KEEP
@pytest.mark.parametrize("arrive", ["one-by-one", "during-the-first-run"])
async def test_a_group_of_files_on_an_old_copy_costs_one_run_together(world: World, arrive: str, keep: bool) -> None:
    """Four files share a copy that names no checksum. After a rebuild one of them is parsed, and the others take its copy."""
    runs = Runs(world, keep=keep)
    old = await world.index("first", NEW)
    for name in ("third", "fourth"):
        await _add_file(world, name)
    others = ["waiting", "third", "fourth"]
    for who in ("first", *others):
        await world.write(who, md5Checksum=runs.new_md5, virtualRecordId=old, hasIndexedCopy=True, indexingStatus=COMPLETED)

    async def rest_arrives() -> None:
        for who in others[1:]:
            await runs.own_message(who)

    assert await runs.rebuild_vectors("first", "waiting") == ["first"]
    if arrive == "during-the-first-run":
        runs.moments["parse"] = rest_arrives
    await runs.own_message("waiting")
    if arrive == "one-by-one":
        await rest_arrives()
    await runs.sent_runs_are_handled()
    assert not runs.moments and len(runs.during) == 1, f"{len(runs.during)} runs for a group of {len(world.ids)}"
    stored = [await world.stored(who) for who in others]
    assert {r["indexingStatus"] for r in stored} == {COMPLETED}
    assert len({r["virtualRecordId"] for r in stored}) == 1
    assert world.copies[stored[0]["virtualRecordId"]]["md5_hash"] == runs.new_md5
    assert await world.reads() == AFTER

    await runs.rebuild_vectors("first", "waiting")
    for who in world.ids:
        if (await world.stored(who))["indexingStatus"] != COMPLETED:
            await runs.own_message(who)
    assert len(runs.during) == 1, "no run at the next rebuild"


@pytest.mark.parametrize("changed_back", [True, False], ids=["changed-back", "changed"])
@pytest.mark.parametrize("twins", [1, 2])
async def test_the_other_files_move_to_a_new_copy_only_when_it_is_of_their_content(
    world: World, two_readers: str, twins: int, changed_back: bool,
) -> None:
    """The files share one finished copy. The first one changes at the source, and its Force reindex reads and stores the new content. Before
    that run ends, the change is taken back and a sync saves the earlier checksum again; or the others changed too, and a sync saved that."""
    runs = Runs(world, keep=True)
    held = await _indexed(world, "first", EARLIER)
    earlier = (await world.stored("first"))["md5Checksum"]
    if twins == 2:
        await _add_file(world, "third")
    others = [who for who in world.ids if who != "first"]
    for who in others:
        await world.write(who, md5Checksum=earlier, virtualRecordId=held, hasIndexedCopy=True, indexingStatus=COMPLETED)
    await world.write_points("first", held, EARLIER, shared_with=others)
    assert await _read_both(world, two_readers) == (BEFORE, BEFORE)

    async def saved_meanwhile() -> None:
        for who in ["first"] if changed_back else others:
            await runs.sync_saves(who, earlier if changed_back else runs.new_md5)

    runs.moments["stored"], runs.forced = saved_meanwhile, True
    await runs.gets_the_new_content("first")
    assert not runs.moments, "the save came between the read and the end of the run"
    first = await world.stored("first")
    assert (first["indexingStatus"], first["virtualRecordId"] == held) == (COMPLETED, False)
    assert world.copies[first["virtualRecordId"]]["md5_hash"] == runs.new_md5
    for who in others:
        stored = await world.stored(who)
        assert (stored["indexingStatus"], stored["virtualRecordId"]) == (COMPLETED, held if changed_back else first["virtualRecordId"]), who
    assert (await _read_both(world, two_readers))[1] == (BEFORE if changed_back else AFTER)
    assert len(runs.during) == 1


@KEEP
async def test_a_copy_stored_for_a_reader_is_not_shared(world: World, two_readers: str, keep: bool) -> None:
    """Automatic indexing is off and a sync saved a checksum. The source changes again, somebody opens the file, and what is stored is of that
    later content and names no checksum. A rebuild does not finish the file on it. The second file has the content of the saved checksum."""
    runs = Runs(world, keep=keep)
    await world.write("first", md5Checksum=runs.new_md5, indexingStatus=ProgressStatus.AUTO_INDEX_OFF.value)
    runs.content = WORDS[EARLIER].encode()
    await runs.opened("first", two_readers)
    first = await world.stored("first")
    assert (first["indexingStatus"], first["md5Checksum"]) == (ProgressStatus.AUTO_INDEX_OFF.value, runs.new_md5)
    held = first["virtualRecordId"]
    assert (_text_of(world, held), world.copies[held].get("md5_hash")) == (EARLIER, None), "the copy names no checksum"
    assert await runs.rebuild_vectors("first") == [], "it was never indexed, so there is nothing to rebuild"
    first = await world.stored("first")
    assert (first["indexingStatus"], first["md5Checksum"], first["virtualRecordId"]) == (ProgressStatus.AUTO_INDEX_OFF.value, runs.new_md5, held)

    runs.content = NEW_TEXT
    await runs.gets_the_new_content("waiting")
    second, got = await world.stored("waiting"), await _read_both(world, two_readers)
    # The first file was opened and never indexed: it can be read, and a search does not find it.
    assert got == ({**NOWHERE, "full text": [EARLIER]}, AFTER), got
    assert (second["indexingStatus"], second["virtualRecordId"] == held) == (COMPLETED, False)
    assert world.copies[second["virtualRecordId"]]["md5_hash"] == runs.new_md5


@KEEP
@pytest.mark.parametrize("holds", ["no-copy", "that-copy"])
async def test_a_file_that_already_names_the_other_files_copy_leaves_it(world: World, two_readers: str, holds: str, keep: bool) -> None:
    """From before: the second file failed and names the first one's copy. Its next run ends on a copy of its own."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    await world.write("first", md5Checksum=runs.new_md5)
    if holds == "that-copy":
        await world.write("waiting", virtualRecordId=held, hasIndexedCopy=True, indexingStatus=FAILED)
    await runs.gets_the_new_content("waiting")
    stored = await world.stored("waiting")
    assert await _read_both(world, two_readers) == (BEFORE, AFTER)
    assert (stored["indexingStatus"], stored["virtualRecordId"] in (None, held)) == (COMPLETED, False)


@KEEP
async def test_the_first_files_later_update_takes_the_second_files_copy(world: World, two_readers: str, keep: bool) -> None:
    """The everyday order: the new checksum is saved on the first file, the second one arrives, then the first one's content update runs."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    await runs.gets_the_new_content("first", NO_RUN)
    await runs.gets_the_new_content("waiting")
    assert await _read_both(world, two_readers) == (BEFORE, AFTER)
    await runs.gets_the_new_content("first")
    await runs.sent_runs_are_handled()

    first, second = await world.stored("first"), await world.stored("waiting")
    assert await _read_both(world, two_readers) == (AFTER, AFTER)
    assert (first["indexingStatus"], second["indexingStatus"], len(runs.during)) == (COMPLETED, COMPLETED, 1), "one parse for both"
    assert first["virtualRecordId"] == second["virtualRecordId"] != held


@KEEP
async def test_a_content_update_does_not_take_the_files_own_earlier_copy_back(world: World, two_readers: str, keep: bool) -> None:
    """From before: the second file was finished on the first one's earlier copy. The first file's next run finds it with the same checksum
    and must not end on that copy again. The second file's own next run sets it right."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    for who in ("first", "waiting"):
        await world.write(who, md5Checksum=runs.new_md5, virtualRecordId=held, hasIndexedCopy=True, indexingStatus=COMPLETED)
    assert await _read_both(world, two_readers) == (BEFORE, BEFORE)

    await runs.gets_the_new_content("first")
    first, _ = await _read_both(world, two_readers)
    assert first == AFTER, f"the first file's reader gets {first}"
    await runs.gets_the_new_content("waiting")
    assert await _read_both(world, two_readers) == (AFTER, AFTER)
    assert {(await world.stored(who))["indexingStatus"] for who in ("first", "waiting")} == {COMPLETED}
    assert len(runs.during) == 1, "one parse for both"


async def test_the_store_hands_over_only_the_content_that_was_asked_about(world: World) -> None:
    """The content the caller looked at must still be the record's when the store writes."""
    held = await world.index("first", NEW)
    own = await world.index("waiting", OWN)
    for who, status in (("first", COMPLETED), ("waiting", QUEUED)):
        await world.write(who, md5Checksum="7" * 32, indexingStatus=status)
    hand_over = world.graph.update_queued_duplicates_status
    first = world.ids["first"]
    # None: the content is not known, so nobody gets the result, a failure included. It has no default: a caller that forgets it is refused.
    for status, run_md5 in ((COMPLETED, "8" * 32), (COMPLETED, None), (FAILED, "8" * 32), (FAILED, None)):
        assert await hand_over(first, status, held, run_md5=run_md5) == 0, (status, run_md5)
    with pytest.raises(TypeError, match="run_md5"):
        await hand_over(first, COMPLETED, held)
    waiting = await world.stored("waiting")
    assert (waiting["indexingStatus"], waiting["virtualRecordId"]) == (QUEUED, own)
    assert await hand_over(first, COMPLETED, held, run_md5="7" * 32) == 1
    assert (await world.stored("waiting"))["virtualRecordId"] == held


@KEEP
@pytest.mark.parametrize("connector", [Connectors.GOOGLE_DRIVE, Connectors.CONFLUENCE])
async def test_a_file_replaced_without_a_checksum_is_not_finished_on_its_earlier_text(
    world: World, two_readers: str, connector: Connectors, keep: bool,
) -> None:
    """New content was saved and its checksum is not known yet; its message is not handled when the whole index is rebuilt."""
    runs = Runs(world, keep=keep)
    held = await _indexed(world, "first", EARLIER)
    await world.write("first", connectorName=connector.value, md5Checksum=None, externalRevisionId="r2", indexedRevisionId="r1")
    await runs.rebuild_vectors("first")
    first = await world.stored("first")
    assert (first["indexingStatus"] == COMPLETED, first["virtualRecordId"], runs.sent_runs()) == (False, held, [world.ids["first"]])
    assert (await _read_both(world, two_readers))[0] == BEFORE, "the earlier text is found until the new one is there"
    await runs.sent_runs_are_handled()
    first = await world.stored("first")
    assert (first["indexingStatus"], first["md5Checksum"], (await _read_both(world, two_readers))[0]) == (COMPLETED, runs.new_md5, AFTER)


@pytest.mark.parametrize("first_handled", ["rebuild", "own-message"])
async def test_unchanged_files_back_from_the_trash_cost_one_run_each(world: World, two_readers: str, first_handled: str) -> None:
    """A sync that finds a deleted file again clears its checksum. A rebuild before the file's own message reads the source once for each file;
    after that neither a sync nor another rebuild reads it again. A rebuild sends one file of a shared copy; the next message of each of
    the others gives it that copy."""
    runs = Runs(world, keep=True)
    names = ["first", "waiting", "third", "fourth"]
    for name in names[2:]:
        await _add_file(world, name)
    for number, name in enumerate(names):
        await _indexed(world, name, NEW)
        batch = f"batch-{number}-{world.org}"
        await world.write(name, isDeleted=True, deleteBatchId=batch)
        restored = {"indexingStatus": ProgressStatus.NOT_STARTED.value, "md5Checksum": None}
        assert await world.graph.restore_records([{"id": world.ids[name], "set": restored}], batch) == [world.ids[name]]

    async def rebuilt() -> None:
        await runs.rebuild_vectors("first", "waiting")  # the two drives; the others are in the second
        await runs.sent_runs_are_handled()

    async def own_messages() -> None:
        for name in names:
            await runs.own_message(name)
        await runs.sent_runs_are_handled()

    for step in (rebuilt, own_messages) if first_handled == "rebuild" else (own_messages, rebuilt):
        await step()
    once = runs.source_reads
    for _ in range(3):
        for name in names:
            await runs.sync_saves(name, runs.new_md5)
        await rebuilt()
    again = runs.source_reads - once
    left = [await world.stored(name) for name in names]
    assert [f["indexingStatus"] for f in left] == [COMPLETED, *[ProgressStatus.NOT_STARTED.value] * 3], "the rebuild sent one of them"
    assert {(f["virtualRecordId"], f["hasIndexedCopy"]) for f in left} == {(left[0]["virtualRecordId"], True)}
    assert await _read_both(world, two_readers) == (AFTER, AFTER), "those that were not sent are found all the same"
    await own_messages()
    files = [await world.stored(name) for name in names]
    assert {f["indexingStatus"] for f in files} == {COMPLETED}, [(f["indexingStatus"], f.get("reason"), f.get("md5Checksum")) for f in files]
    assert (once <= len(names), again) == (True, 0), f"{once} runs for {len(names)} files, then {again}"


@pytest.mark.parametrize("alone", [True, False], ids=["alone", "beside-other-content"])
@pytest.mark.parametrize("form", ["text/html", "application/json", "base64"])
async def test_a_rebuild_leaves_the_checksum_that_the_next_sync_compares_with(world: World, form: str, alone: bool) -> None:
    """The stored copy of a page names the checksum of its cleaned text, the source sends the one of its bytes; other sources send base64.
    ``beside-other-content``: another file holds the id with a checksum of other content. A page cannot be compared then, and is not finished;
    base64 can."""
    runs = Runs(world, keep=False)
    held = await _indexed(world, "first", EARLIER)
    named = world.copies[held]["md5_hash"]
    of_the_source = base64.b64encode(bytes.fromhex(named)).decode() if form == "base64" else "c" * 32
    await world.write("first", mimeType="text/plain" if form == "base64" else form, md5Checksum=of_the_source)
    if not alone:
        await world.write("waiting", virtualRecordId=held, indexingStatus=COMPLETED, md5Checksum="d" * 32)
    await runs.rebuild_vectors("first")
    first, finishes = await world.stored("first"), alone or form == "base64"
    assert (first["indexingStatus"] == COMPLETED, first["virtualRecordId"]) == (finishes, held)
    assert (len(runs.sent_runs()), runs.source_reads) == (int(not finishes), 0)
    assert (first["md5Checksum"], world.copies[held]["md5_hash"]) == (of_the_source, named), "an unchanged file would look changed to the next sync"


LONG_PDF = b"%PDF-1.4 a file with too many pages"


async def _long_pdf_arrives(world: World, runs: Runs) -> None:
    """The message of the file's update, after a sync saved what the source says about the new content."""
    runs.content = LONG_PDF
    with patch("app.modules.parsers.pdf.page_count.count_pdf_pages", AsyncMock(return_value=501)):
        await runs.handle(EventTypes.UPDATE_RECORD.value, {
            "recordId": world.ids["first"], "orgId": world.org, "recordName": "first.pdf", "mimeType": "application/pdf", "extension": "pdf",
            "connectorName": (await world.stored("first"))["connectorName"], "connectorId": world.drives["first"],
            "origin": OriginTypes.CONNECTOR.value, "recordType": "FILE", "version": 2, "is_final_failure": True,
        })


async def _saved_as_a_long_pdf(world: World, runs: Runs, connector: Connectors) -> None:
    await world.write("first", connectorName=connector.value, mimeType="application/pdf")
    await runs.sync_saves("first", hashlib.md5(LONG_PDF).hexdigest())
    await world.write("first", indexingStatus=ProgressStatus.NOT_STARTED.value)


@pytest.mark.parametrize("connector", [Connectors.GOOGLE_DRIVE, Connectors.CONFLUENCE])
@pytest.mark.parametrize("names", ["checksum", "no-checksum"])
@pytest.mark.parametrize("after", ["un-indexed", "un-index-fails"])
async def test_a_file_replaced_by_a_pdf_over_the_page_limit_does_not_keep_its_earlier_text(
    world: World, two_readers: str, connector: Connectors, names: str, after: str,
) -> None:
    """One write says why the file is not indexed and takes the earlier text out of every read, before anything is deleted. A stored copy that
    names no checksum: the revision shows the change where it says something about the content; elsewhere nothing does, and the index stays."""
    runs = Runs(world, keep=True)
    held = await _indexed(world, "first", EARLIER)
    if names == "no-checksum":
        del world.copies[held]["md5_hash"]
        await world.write("first", externalRevisionId="r2", indexedRevisionId="r1")
    await _saved_as_a_long_pdf(world, runs, connector)
    fails = patch("app.modules.indexing.unindex.unindex_record", AsyncMock(side_effect=IndexingError("graph down")))
    with fails if after == "un-index-fails" else contextlib.nullcontext():
        await _long_pdf_arrives(world, runs)
    first = await world.stored("first")
    if (connector, names) == (Connectors.CONFLUENCE, "no-checksum"):
        assert (first["indexingStatus"], bool(first["indexingNote"]), (await _read_both(world, two_readers))[0]) == (COMPLETED, True, BEFORE)
        return
    if after == "un-indexed":
        assert (first["indexingStatus"], "500" in first["reason"]) == (ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, True), first
    assert first["indexingStatus"] != COMPLETED
    assert (await _read_both(world, two_readers))[0] == NOWHERE


@pytest.mark.parametrize("names", ["checksum", "same-bytes-read", "nothing"])
async def test_an_unchanged_pdf_over_the_page_limit_keeps_its_text(world: World, two_readers: str, names: str) -> None:
    """Indexed before there was a limit. ``nothing``: neither the stored copy nor the record says what was indexed."""
    runs = Runs(world, keep=True)
    held = await _indexed(world, "first", EARLIER)
    if names == "checksum":
        world.copies[held]["md5_hash"] = hashlib.md5(LONG_PDF).hexdigest()
    else:
        del world.copies[held]["md5_hash"]
        await world.write("first", contentRev=content_revision(LONG_PDF if names == "same-bytes-read" else b"its blocks"))
    await _saved_as_a_long_pdf(world, runs, Connectors.GOOGLE_DRIVE)
    await _long_pdf_arrives(world, runs)
    first = await world.stored("first")
    assert (first["indexingStatus"], first["virtualRecordId"], bool(first["indexingNote"]), runs.raised) == (COMPLETED, held, True, [])
    assert (await _read_both(world, two_readers))[0] == BEFORE


async def test_nothing_is_finished_on_the_earlier_text_while_the_stored_copy_cannot_be_read(world: World, two_readers: str) -> None:
    runs = Runs(world, keep=True)
    await _indexed(world, "first", EARLIER)
    await _saved_as_a_long_pdf(world, runs, Connectors.GOOGLE_DRIVE)
    blobs = runs.handler.event_processor.sink_orchestrator.blob_storage
    with patch.object(blobs, "get_record_from_storage", AsyncMock(side_effect=TimeoutError("storage down"))):
        with pytest.raises(Exception, match="storage down"):
            await _long_pdf_arrives(world, runs)
    assert (await world.stored("first"))["indexingStatus"] != COMPLETED
    await _long_pdf_arrives(world, runs)
    assert (await world.stored("first"))["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert (await _read_both(world, two_readers))[0] == NOWHERE


@pytest.mark.parametrize("sweep", [True, False], ids=["sweep-on", "sweep-off"])
@pytest.mark.parametrize("end", [DOWNLOAD, LOCKED_AT_DOWNLOAD])
async def test_a_file_that_cannot_be_downloaded_says_nothing_about_the_files_that_wait(
    world: World, monkeypatch: pytest.MonkeyPatch, end: str, sweep: bool,
) -> None:
    """The run ends before it has any bytes. One of the waiting files comes from another connector. The sweep gives each its own run; while it is
    switched off nothing would send them, so they end with the first."""
    runs = Runs(world, keep=True)
    names = await _files_wait(world, runs, 3)
    world.drives[names[1]] = world.drives["first"]
    await world.write(names[1], connectorName=Connectors.CONFLUENCE.value, connectorId=world.drives["first"])
    if not sweep:
        monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "0")
    runs.fails = end
    await _run_of_the_first(world, runs)
    runs.fails = ""
    ended = (await world.stored("first"))["indexingStatus"]
    assert ended == ("PASSWORD_PROTECTED" if end == LOCKED_AT_DOWNLOAD else FAILED)
    files = [await world.stored(who) for who in names]
    if not sweep:
        assert ([f["indexingStatus"] for f in files], all(f["reason"] for f in files)) == ([ended] * 3, True)
        return
    assert [f["indexingStatus"] for f in files] == [QUEUED] * 3
    await _sweep(world, runs)
    await runs.sent_runs_are_handled()
    assert [(await world.stored(who))["indexingStatus"] for who in ("first", *names)] == [ended, *[COMPLETED] * 3]
