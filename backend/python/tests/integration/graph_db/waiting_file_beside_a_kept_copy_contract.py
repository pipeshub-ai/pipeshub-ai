"""A waiting file and the first file's result while the first file's old copy is kept.

A run that replaces indexed content writes the new copy under an id of its own and leaves the file on the old copy until the new one is
whole (``keep_old_copy``). That is the default once every consumer is known to follow it. The cases check that the old copy was really
kept: the file names it, beside the new one, while the run is parsing, and its points and its stored copy are there afterwards.

A failed run leaves the first file on its old copy, an empty result moves it to an empty new one, a finished one to the new content. The
waiting file takes the id over from the finished one only. The run, its parse and its commit (``SwapCommitter``) are the real ones over
the real graph and vector store. Replaced: the answer about the other consumers, the download, the broker, the embedding, and the
release of the old copy, which comes minutes later. Shares the world of ``waiting_file_keeps_its_index_contract``.
"""
from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import EventTypes, OriginTypes
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.indexing import keep_old_copy
from app.modules.indexing.connector_off_events import run_checksum
from app.modules.transformers.swap_commit import SwapCommitter
from app.services.graph_db.common.record_visibility import (
    HAS_INDEXED_COPY,
    PENDING_VIRTUAL_RECORD_ID,
)
from app.services.messaging.kafka.handlers import record as record_module
from app.services.vector_db.collection_locator import StaticCollectionLocator
from tests.integration.graph_db.waiting_file_after_an_empty_result_contract import (
    EMPTY,
    NO_TEXT,
    Service,
    _read_after_a_rebuild,
)
from tests.integration.graph_db.waiting_file_keeps_its_index_contract import (
    COMPLETED,
    EARLIER,
    FAILED,
    NEW,
    OWN,
    QUEUED,
    RECORDS,
    WORDS,
    World,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

NEW_TEXT = WORDS[NEW].encode()


class KeepingService(Service):
    """The indexing service with the old copy kept. ``during`` holds the ids the file named while it was parsed: its own and the new one."""

    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.content, self.error = NO_TEXT, None
        self.during: list[tuple[str | None, str | None]] = []
        events = self.handler.event_processor
        processor, sink = events.processor, events.sink_orchestrator
        sink.graph_provider = world.graph
        sink.vector_store = SimpleNamespace(
            collection_registry=processor.indexing_pipeline.collection_registry, vector_db_service=world.vectors,
            collection_locator=StaticCollectionLocator([world.collection]),
            _record_context=lambda _org, record: SimpleNamespace(connector_id=record.connector_id), _resync_membership_after_write=AsyncMock(),
        )
        sink.release_abandoned_virtual_record = self.released = AsyncMock()
        sink.swap = self.swap = SwapCommitter(sink)
        self.swap._release_after_grace = AsyncMock()  # type: ignore[method-assign]
        processor.stage_ingress = SimpleNamespace(on_indexed=AsyncMock())
        parse = processor.process_md_document

        async def watched(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:  # noqa: ANN401
            doc = await world.graph.get_document(kwargs["recordId"], RECORDS, raise_on_error=True)
            self.during.append((doc.get("virtualRecordId"), doc.get(PENDING_VIRTUAL_RECORD_ID)))
            if self.error is not None:
                raise self.error
            async for event in parse(*args, **kwargs):
                yield event

        processor.process_md_document = watched

    async def _index(self, ctx: Any) -> None:  # noqa: ANN401
        """The new content is written under the new id, then the real commit moves the file to it. A rebuild has no new copy to commit."""
        world, record = self.world, ctx.record
        who, run = next(w for w, key in world.ids.items() if key == record.id), keep_old_copy.current_swap(record.id, record.virtual_record_id)
        if run is None:
            await super()._index(ctx)
            return
        await world.write_points(who, record.virtual_record_id, NEW)
        world.store_copy(who, record.virtual_record_id, NEW)
        world.copies[record.virtual_record_id]["md5_hash"] = run_checksum(record.id)  # as the store writes it
        assert await self.swap.commit(ctx, run, {"indexingStatus": COMPLETED, HAS_INDEXED_COPY: True})
        await self.swap.finish(ctx, run)

    async def handle(self, event_type: str, payload: dict[str, Any]) -> None:
        with (
            patch.object(record_module, "generate_jwt", AsyncMock(return_value="t")),
            patch.object(record_module, "make_api_call", AsyncMock(return_value={"data": self.content})),
            patch.object(keep_old_copy, "swap_allowed", AsyncMock(return_value=True)),
            contextlib.suppress(DocumentProcessingError),
        ):
            async for _ in self.handler.process_event(event_type, payload):
                pass

    async def saved(self, who: str) -> None:
        """The file is saved with ``content``, and its own message is handled for the last time."""
        w = self.world
        await w.write(who, indexingStatus=QUEUED)
        stored = await w.stored(who)
        await self.handle(EventTypes.UPDATE_RECORD.value, {
            "recordId": w.ids[who], "orgId": w.org, "recordName": f"{who}.txt", "mimeType": "text/plain", "extension": "txt",
            "connectorName": stored["connectorName"], "connectorId": w.drives[who], "origin": OriginTypes.CONNECTOR.value, "recordType": "FILE",
            "version": 2, "virtualRecordId": stored.get("virtualRecordId"), "is_final_failure": True,
        })


async def _run_of_the_first(world: World, content: bytes, error: Exception | None = None, *, indexed: bool) -> tuple[KeepingService, str, str, str | None]:
    """The first file is saved with ``content`` while a file with the same bytes waits. Returns the service, the first file's old id, the id its
    run wrote under, and the waiting file's own id."""
    service = KeepingService(world)
    service.content, service.error = content, error
    old, own = await world.index("first", EARLIER), await world.index("waiting", OWN) if indexed else None
    same = service.handler.event_processor._hash_for_dedup(content, "FILE", "text/plain")
    assert same, "the content has a checksum"
    await world.write("waiting", indexingStatus=QUEUED, md5Checksum=same)
    await service.saved("first")
    assert len(service.during) == 1, f"one parse, of the first file: {service.during}"
    named, new = service.during[0]
    assert named == old, f"while it was parsed the first file named {named}, its old copy is {old}"
    assert new not in (None, old), "the run wrote beside the old copy"
    _, points, stored = await world.holds(old)
    assert (points, stored) == (2, True), "the old copy is still there after the run"
    return service, old, new, own


@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "new"])
async def test_a_failure_beside_a_kept_copy_leaves_the_waiting_files_id(world: World, indexed: bool) -> None:
    service, old, new, own = await _run_of_the_first(world, NEW_TEXT, DocumentProcessingError("cannot be read"), indexed=indexed)
    first, waiting = await world.stored("first"), await world.stored("waiting")
    assert (first["indexingStatus"], first["virtualRecordId"], first.get(PENDING_VIRTUAL_RECORD_ID)) == (FAILED, old, None)
    service.released.assert_awaited_once_with(world.org, new)
    kept, got = [OWN] if indexed else [], await world.reads()
    ids = f"the waiting file holds {waiting.get('virtualRecordId')}, its own is {own}, the first file's is {old}"
    assert got == {"search": kept, "full text": kept, "grep": kept}, f"the reader of the waiting file gets {got}; {ids}"
    assert (waiting["indexingStatus"], waiting.get("virtualRecordId")) == (FAILED, own), ids


@pytest.mark.parametrize("later", [False, True], ids=["waiting", "saved-later"])
@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "new"])
async def test_an_empty_result_beside_a_kept_copy_leaves_the_waiting_files_id(world: World, indexed: bool, later: bool) -> None:
    """``later``: the second file is saved again after the first one ended EMPTY, and finds it finished."""
    service, old, new, own = await _run_of_the_first(world, NO_TEXT, indexed=indexed)
    if later:
        await service.saved("waiting")
        assert len(service.during) == 1, "the second file is not parsed"
    first, waiting = await world.stored("first"), await world.stored("waiting")
    assert (first["indexingStatus"], first["virtualRecordId"], first.get(PENDING_VIRTUAL_RECORD_ID)) == (EMPTY, new, None)
    ids = f"the waiting file holds {waiting.get('virtualRecordId')}, its own is {own}, the first file's are {old} and {new}"
    assert (waiting["indexingStatus"], waiting.get("virtualRecordId")) == (EMPTY, own), ids
    await _read_after_a_rebuild(world, service, new, own)


@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "new"])
async def test_a_finished_result_beside_a_kept_copy_hands_over_the_new_id(world: World, indexed: bool) -> None:
    """The control: with an index that exists the id does go over, and it is the new copy's, not the kept one's."""
    _, old, new, _ = await _run_of_the_first(world, NEW_TEXT, indexed=indexed)
    ended = {who: await world.stored(who) for who in world.ids}
    held = {who: (doc["indexingStatus"], doc.get("virtualRecordId"), doc.get(PENDING_VIRTUAL_RECORD_ID)) for who, doc in ended.items()}
    assert held == {"first": (COMPLETED, new, None), "waiting": (COMPLETED, new, None)}, f"the old copy is {old}"
    got = await world.reads()
    assert (got["search"], got["full text"]) == ([NEW], [NEW]), got
