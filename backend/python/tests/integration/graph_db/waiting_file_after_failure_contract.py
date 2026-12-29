"""What may happen around the failure a waiting file takes over: every way it is written, a write that lands in between, and the
rebuild of the vectors afterwards. Shares the world of ``waiting_file_keeps_its_index_contract``."""
from __future__ import annotations

import asyncio
import contextvars
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app import indexing_main
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    OriginTypes,
    ProgressStatus,
)
from app.core import org_context
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.models.entities import FileRecord, RecordType
from app.services.graph_db.common.record_visibility import HAS_INDEXED_COPY
from app.services.messaging.config import Topic
from app.services.messaging.kafka.handlers import record as record_module
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.waiting_file_beside_a_kept_copy_contract import (
    NEW_TEXT,
    KeepingService,
)
from tests.integration.graph_db.waiting_file_keeps_its_index_contract import (
    COMPLETED,
    EARLIER,
    FAILED,
    NEW,
    OWN,
    QUEUED,
    RECORDS,
    SAME_BYTES,
    World,
    logger,
)
from tests.support.record_handler import make_record_handler

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.messaging.kafka.handlers.record import RecordEventHandler

EMPTY = ProgressStatus.EMPTY.value


def _handler(world: World) -> RecordEventHandler:
    handler = make_record_handler()
    handler.event_processor.graph_provider = world.graph
    handler.event_processor.processor.sink_orchestrator = None
    handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://connectors.example"}})
    return handler


async def _waiting_behind(world: World, *, indexed: bool = True) -> tuple[str, str | None]:
    first = await world.index("first", EARLIER)
    own = await world.index("waiting", OWN) if indexed else None
    for who in world.ids:
        await world.write(who, md5Checksum=SAME_BYTES, indexingStatus=QUEUED)
    return first, own


@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "new"])
@pytest.mark.parametrize("status", [FAILED, ProgressStatus.PASSWORD_PROTECTED.value, COMPLETED])
async def test_only_a_finished_result_hands_over_the_id_and_the_copies_are_named(world: World, status: str, indexed: bool) -> None:
    first, own = await _waiting_behind(world, indexed=indexed)
    await world.write("first", indexingStatus=status)
    copies: list[str] = []
    assert await world.graph.update_queued_duplicates_status(world.ids["first"], status, first, promoted_ids=copies, run_md5=SAME_BYTES) == 1
    stored = await world.stored("waiting")
    ended = (stored["indexingStatus"], stored.get("virtualRecordId"))
    assert ended == (status, first if status == COMPLETED else own), f"the waiting file ended as {ended}, its own id is {own}, the first file's is {first}"
    assert copies == [world.ids["waiting"]], f"the store named {copies}"


async def test_a_failure_settled_without_raising_keeps_the_waiting_files_id(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stranded sweep is off and the next file cannot be sent: the third place that writes the failure."""
    first, own = await _waiting_behind(world)
    await world.write("first", indexingStatus=FAILED)
    handler = _handler(world)
    handler.producer.send_event = AsyncMock(side_effect=ConnectionError("broker down"))
    monkeypatch.setattr(record_module, "messaging_env", SimpleNamespace(stranded_record_republish_after_seconds=0))
    await handler._release_queued_copies(world.ids["first"])
    stored = await world.stored("waiting")
    ended, got = (stored["indexingStatus"], stored.get("virtualRecordId")), await world.reads()
    assert ended == (FAILED, own), f"the waiting file ended as {ended}, its own id is {own}, the first file's is {first}; its reader gets {got}"
    assert got == {"search": [OWN], "full text": [OWN], "grep": [OWN]}, f"its reader gets {got}"


#: A write of the waiting file that lands after the store read who waits, and before it writes the failure: the fields, and the end status.
BETWEEN = {
    "saved with other bytes": ({"md5Checksum": "7" * 32}, QUEUED),  # it waits for the run of its own save
    "saved and sent again": ({"md5Checksum": "7" * 32, "indexingStatus": "NOT_STARTED"}, "NOT_STARTED"),
    "its own run started": ({"indexingStatus": "IN_PROGRESS"}, "IN_PROGRESS"),
    "a re-index is asked for": ({"refreshIntentId": "ask-1"}, QUEUED),
    "moved to another drive": ({"connectorId": "the first file's"}, None),
    "put in the trash": ({"isDeleted": True}, None),
}


@pytest.mark.parametrize("what", BETWEEN)
async def test_a_write_in_between_never_leaves_the_first_files_id(world: World, what: str) -> None:
    first, own = await _waiting_behind(world)
    fields, status = BETWEEN[what]
    if "connectorId" in fields:
        fields = {"connectorId": world.drives["first"]}
    promote, landed = world.graph._promote_queued_copies, []

    async def after_the_write(*args: object, **kwargs: object) -> int:
        await world.write("waiting", **fields)
        landed.append(True)
        return await promote(*args, **kwargs)

    with patch.object(world.graph, "_promote_queued_copies", after_the_write):
        await world.run_of_first_fails(DocumentProcessingError("cannot be read"), next_can_be_sent=True)
    stored = await world.stored("waiting")
    assert landed
    assert stored.get("virtualRecordId") == own, f"{what}: holds {stored.get('virtualRecordId')}, the first file's is {first}"
    assert all(stored.get(name) == value for name, value in fields.items() if name != "indexingStatus")
    assert stored["indexingStatus"] == (status or FAILED)
    assert await world.graph.get_records_by_virtual_record_id(first) == [world.ids["first"]]


async def test_a_file_saved_with_other_bytes_is_sent_again_by_the_sweep_when_its_event_is_lost(world: World) -> None:
    """It no longer waits for the first file and is still QUEUED. ``_republish_stranded_records`` sends it, and that run indexes it."""
    first, own = await _waiting_behind(world)
    promote = world.graph._promote_queued_copies

    async def after_the_save(*args: object, **kwargs: object) -> int:
        await world.write("waiting", md5Checksum="7" * 32)
        return await promote(*args, **kwargs)

    with patch.object(world.graph, "_promote_queued_copies", after_the_save):
        await world.run_of_first_fails(DocumentProcessingError("cannot be read"), next_can_be_sent=True)
    assert (await world.stored("waiting"))["indexingStatus"] == QUEUED

    sent: list[tuple[str, dict[str, Any]]] = []

    async def send_event(*, topic: str, event_type: str, payload: dict[str, Any], key: str) -> bool:
        assert (topic, key) == (Topic.RECORD_EVENTS.value, payload["recordId"])
        sent.append((event_type, payload))
        return True

    async def run(work: Awaitable[Any]) -> Any:  # noqa: ANN401
        return await work

    later = get_epoch_timestamp_in_ms() + 2 * 3_600_000
    with patch.object(indexing_main, "get_epoch_timestamp_in_ms", lambda: later):
        await indexing_main._republish_stranded_records(
            graph_provider=world.graph, logger=logger, producer=SimpleNamespace(send_event=send_event), run_coordination=run,
            concurrency_manager=None, page_size=50, org_id=world.org, owned_connectors=list(world.drives.values()),
        )
    assert [payload["recordId"] for _, payload in sent] == [world.ids["waiting"]], "the sweep sends the saved file, and only it"

    service = KeepingService(world)
    service.content = NEW_TEXT
    await service.handle(*sent[0])
    stored, got = await world.stored("waiting"), await world.reads()
    assert stored["indexingStatus"] == COMPLETED
    assert stored["virtualRecordId"] not in (None, first, own)
    assert (got["search"], got["full text"]) == ([NEW], [NEW]), got


async def test_a_waiting_file_of_another_organisation_is_not_touched(world: World) -> None:
    await _waiting_behind(world)
    other, key = uuid.uuid4().hex[:24], str(uuid.uuid4())
    async def as_other(step: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
        """Bound to the other organisation, in a context of its own: one organisation cannot be bound inside another."""
        async def run() -> Any:  # noqa: ANN401
            with org_context.for_org(other, job="waiting-file-other-org"):
                return await step()

        return await asyncio.create_task(run(), context=contextvars.Context())

    async def set_up() -> dict[str, Any]:
        await world.graph.batch_upsert_nodes([{
            "id": other, "name": "x", "accountType": "individual", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], CollectionNames.ORGS.value)
        await world.graph.batch_upsert_nodes([{
            "id": f"drive-{key}", "orgId": other, "name": "Drive", "type": "Drive", "appGroup": "Google Workspace", "scope": "team", "isActive": True,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], CollectionNames.APPS.value)
        await world.graph.batch_upsert_records([FileRecord(
            id=key, org_id=other, record_name="other.txt", record_type=RecordType.FILE, external_record_id=f"ext-{key}", version=1,
            origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id=f"drive-{key}", mime_type="text/plain", is_file=True,
            extension="txt", size_in_bytes=64, indexing_status=QUEUED,
        )])
        assert await world.graph.update_node(key, RECORDS, {"md5Checksum": SAME_BYTES, "indexingStatus": QUEUED, "virtualRecordId": "theirs"})
        return await world.graph.get_document(key, RECORDS)

    async def clean_up() -> None:
        for node, collection in ((key, RECORDS), (key, CollectionNames.FILES.value), (f"drive-{key}", CollectionNames.APPS.value), (other, CollectionNames.ORGS.value)):
            await world.graph.delete_nodes([node], collection)

    before = await as_other(set_up)
    try:
        await world.run_of_first_fails(DocumentProcessingError("cannot be read"), next_can_be_sent=True)
        assert (await world.stored("waiting"))["indexingStatus"] == FAILED
        assert before
        assert await as_other(lambda: world.graph.get_document(key, RECORDS)) == before
    finally:
        await as_other(clean_up)


async def _rebuild_vectors(world: World, who: str) -> None:
    """The whole-index rebuild: the status is reset, then a vector-only event reads the stored copy the record's id leads to."""
    await world.write(who, indexingStatus="NOT_STARTED")
    handler = _handler(world)

    async def index(ctx: Any) -> None:  # noqa: ANN401
        assert await world.graph.update_node(ctx.record.id, RECORDS, {"indexingStatus": COMPLETED, HAS_INDEXED_COPY: True})

    handler.event_processor.sink_orchestrator = SimpleNamespace(
        blob_storage=world, index=index, reproject_named_entities=AsyncMock(), entity_vector_store=None,
    )
    handler.event_processor.processor.indexing_pipeline.delete_points_for_virtual_record = AsyncMock()
    record = await world.stored(who)
    async for _ in handler.process_event(EventTypes.REINDEX_RECORD.value, {
        "recordId": world.ids[who], "orgId": world.org, "recordName": f"{who}.txt", "mimeType": "text/plain", "extension": "txt",
        "connectorName": Connectors.GOOGLE_DRIVE.value, "connectorId": world.drives[who], "origin": OriginTypes.CONNECTOR.value, "recordType": "FILE",
        "version": 1, "vectorDbOnly": True, "virtualRecordId": record.get("virtualRecordId"),
    }):
        pass


@pytest.mark.parametrize("copy_replaced", [False, True], ids=["before-the-copy", "after-the-copy"])
async def test_a_rebuild_after_the_failure_reads_the_waiting_files_own_copy(world: World, copy_replaced: bool) -> None:
    first, _ = await _waiting_behind(world)
    if copy_replaced:
        world.store_copy("first", first, NEW)
    await world.run_of_first_fails(DocumentProcessingError("cannot be read"), next_can_be_sent=True)
    await _rebuild_vectors(world, "waiting")
    assert (await world.stored("waiting"))["indexingStatus"] == COMPLETED, "the rebuild is to end well"
    got = await world.reads()
    assert got["full text"] == [OWN], f"after the rebuild the reader of the waiting file gets {got}"
