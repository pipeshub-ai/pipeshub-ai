"""A custom source item's content is replaced, or taken away, while an earlier version of it is being indexed.

The writer's change and the run's last write and the deindexRecord handler run against a real store, in both orders.
The vector side is stood in for: what is checked is what the record says about being searchable, and which copy is released.
"""

from __future__ import annotations

import contextvars
import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.config.constants.arangodb import (
    AccessRule,
    CollectionNames,
    Connectors,
    ProgressStatus,
)
from app.core.org_context import for_org
from app.events.events import EventProcessor
from app.exceptions.indexing_exceptions import SupersededRun
from app.models.entities import Record, RecordType
from app.modules.indexing import keep_old_copy
from app.modules.indexing.connector_off_events import begin_run_revision
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.messaging.kafka.handlers import record as record_handler
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORDS = CollectionNames.RECORDS.value
SOURCE = Connectors.CUSTOM_SOURCE
OTHER = Connectors.GOOGLE_DRIVE
COMPLETED = ProgressStatus.COMPLETED.value
LOG = logging.getLogger("replaced-content")

OWED = ("classifyOwed", "entitiesOwed")


class World:
    def __init__(self, provider: IGraphDBProvider) -> None:
        self.provider = provider
        self.org = uuid.uuid4().hex[:24]
        self.made: list[str] = []

    async def record(self, connector: Connectors = SOURCE, *, indexed: bool = False) -> str:
        """A record on revision r1 that a run is indexing; ``indexed`` when an earlier copy of it is searchable."""
        key = uuid.uuid4().hex
        record = Record(
            id=key, org_id=self.org, record_name="item", record_type=RecordType.FILE, external_record_id=key,
            external_revision_id="r1", storage_document_id="doc-r1", version=1, origin="CONNECTOR",
            connector_name=connector, connector_id=f"{self.org}-source", mime_type="text/plain",
        )
        document = record.to_arango_base_record()
        document["indexingStatus"] = ProgressStatus.IN_PROGRESS.value
        if indexed:
            document.update(virtualRecordId=f"old-{key}", hasIndexedCopy=True)
        await self.provider.batch_upsert_nodes([document], RECORDS)
        self.made.append(key)
        return key

    async def stored(self, key: str) -> dict[str, Any]:
        return await self.provider.get_document(key, RECORDS, raise_on_error=True)

    async def searchable(self, key: str) -> bool:
        return is_searchable_record(await self.stored(key))

    async def take_content_away(self, key: str) -> None:
        """What the writer stores for ``none``."""
        assert await self.provider.update_node(key, RECORDS, {
            "externalRevisionId": None, "storageDocumentId": None, "virtualRecordId": None, "hasIndexedCopy": False,
            "md5Checksum": None,
            "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
        })

    async def replace_content(self, key: str) -> None:
        assert await self.provider.update_node(key, RECORDS, {
            "externalRevisionId": "r2", "storageDocumentId": "doc-r2", "indexingStatus": ProgressStatus.QUEUED.value,
            "md5Checksum": None,
        })

    async def clean_up(self) -> None:
        if self.made:
            await self.provider.delete_nodes(self.made, RECORDS)


class Run:
    """A run that read the record when it held revision r1, finishing later."""

    def __init__(self, world: World, key: str, connector: Connectors = SOURCE) -> None:
        self.world, self.key, self.connector = world, key, connector
        self.context = contextvars.copy_context()
        self.context.run(begin_run_revision, {"_key": key, "externalRevisionId": "r1"})
        self.released: list[tuple[str, str]] = []
        self.sink = SinkOrchestrator(MagicMock(), MagicMock(), MagicMock(), world.provider, LOG, MagicMock())

        async def release(org_id: str, vrid: str) -> None:
            self.released.append((org_id, vrid))

        self.sink.release_abandoned_virtual_record = release
        self.sink._tell_record_indexed = AsyncMock()

    async def finish(self) -> bool:
        record = SimpleNamespace(
            id=self.key, virtual_record_id=f"new-{self.key}", connector_name=self.connector, connector_id="c",
            external_record_group_id=None, org_id=self.world.org, external_revision_id="r1", is_vlm_ocr_processed=False,
        )
        ctx = SimpleNamespace(record=record, settings={}, indexed_at_ms=None)

        for variable, value in self.context.items():
            variable.set(value)
        with for_org(self.world.org, job="replaced-content-test"), patch("app.modules.transformers.sink_orchestrator.notify_record_indexed", AsyncMock()):
            return await self.sink._update_indexing_status(ctx)

    async def refused(self) -> bool:
        try:
            await self.finish()
        except SupersededRun:
            return True
        return False


async def deindex(world: World, key: str, vrid: str | None = None) -> AsyncMock:
    handler = object.__new__(record_handler.RecordEventHandler)
    handler.logger = LOG
    handler.event_processor = SimpleNamespace(graph_provider=world.provider, processor=None)
    with patch("app.modules.indexing.unindex.unindex_record", AsyncMock()) as unindex:
        await handler._deindex_record(key, {"virtualRecordId": vrid, "orgId": world.org})
    return unindex


# --- the content is taken away ----------------------------------------------------------------------------------------


async def removed_then_the_run_ends(world: World) -> None:
    key = await world.record()
    run = Run(world, key)
    await world.take_content_away(key)
    await deindex(world, key)

    assert await run.refused()

    stored = await world.stored(key)
    assert not is_searchable_record(stored)
    assert stored["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
    assert run.released == [(world.org, f"new-{key}")]


async def the_run_ends_then_the_handler(world: World) -> None:
    key = await world.record()
    run = Run(world, key)
    await world.take_content_away(key)
    assert await run.refused()

    unindex = await deindex(world, key)

    assert not await world.searchable(key)
    unindex.assert_awaited_once()


async def a_run_that_already_marked_it_is_undone(world: World) -> None:
    """The handler decides by the content: a record with none is removed whatever its status says."""
    key = await world.record()
    await world.take_content_away(key)
    assert await world.provider.update_node(
        key, RECORDS,
        {"indexingStatus": COMPLETED, "hasIndexedCopy": True, "virtualRecordId": f"old-{key}", **dict.fromkeys(OWED, True)},
    )

    unindex = await deindex(world, key, f"old-{key}")

    stored = await world.stored(key)
    assert not is_searchable_record(stored)
    assert stored.get("virtualRecordId") is None
    assert [stored.get(name) for name in OWED] == [None] * len(OWED)  # they described the copy that left
    unindex.assert_awaited_once()


async def the_handler_leaves_new_content(world: World) -> None:
    key = await world.record()
    assert await world.provider.update_node(key, RECORDS, {"indexingStatus": COMPLETED, "hasIndexedCopy": True})

    unindex = await deindex(world, key)

    assert await world.searchable(key)
    unindex.assert_not_awaited()


# --- the content is replaced ------------------------------------------------------------------------------------------


async def replaced_during_the_run(world: World) -> None:
    key = await world.record(indexed=True)
    run = Run(world, key)
    await world.replace_content(key)

    assert await run.refused()

    stored = await world.stored(key)
    assert stored["indexingStatus"] == ProgressStatus.QUEUED.value  # the queued run has the new text to do
    assert stored["virtualRecordId"] == f"old-{key}"                # and the copy people can search stays until then
    assert is_searchable_record(stored)
    assert run.released == []


async def unchanged_content_completes(world: World) -> None:
    key = await world.record()

    assert await Run(world, key).finish()

    assert await world.searchable(key)


async def a_replacement_copy_is_not_moved_to(world: World) -> None:
    key = await world.record(indexed=True)
    run = Run(world, key)
    assert await world.provider.update_node(key, RECORDS, {keep_old_copy.PENDING_VIRTUAL_RECORD_ID: f"new-{key}"})
    run.context.run(keep_old_copy.begin_swap, keep_old_copy.SwapRun(key, world.org, f"old-{key}", f"new-{key}"))
    run.sink.swap._require_points = AsyncMock()
    await world.replace_content(key)

    assert await run.refused()

    stored = await world.stored(key)
    assert stored["virtualRecordId"] == f"old-{key}"
    assert stored["indexingStatus"] == ProgressStatus.QUEUED.value


# --- a duplicate that attaches to a finished twin ----------------------------------------------------------------------


async def an_attach_does_not_mark_replaced_content(world: World) -> None:
    for change in (world.take_content_away, world.replace_content):
        key = await world.record()
        processor = object.__new__(EventProcessor)
        processor.logger, processor.graph_provider, processor.config_service = LOG, world.provider, MagicMock()
        for name in ("mark_record_status", "_copy_twin_edges", "_clear_pending", "sync_vector_membership", "_settle_owed_inline"):
            setattr(processor, name, AsyncMock())

        async def meanwhile(_doc: dict, key: str = key, change: Any = change) -> None:  # noqa: ANN401
            await change(key)

        processor._sync_entities_for_attached_copy = meanwhile
        twin = {"virtualRecordId": f"twin-{key}", "indexingStatus": COMPLETED, "extractionStatus": COMPLETED}
        refused = False
        with for_org(world.org, job="replaced-content-test"), patch(
            "app.services.featureflag.platform_settings.named_entities_owed", AsyncMock(return_value=False),
        ):
            try:
                doc = {**await world.stored(key), "_key": key}
                await processor._attach_to_finished_twin(twin, doc, content_rev=None)
            except SupersededRun:
                refused = True

        assert refused, change.__name__
        stored = await world.stored(key)
        assert stored["indexingStatus"] != COMPLETED, change.__name__
        assert not is_searchable_record(stored), change.__name__


# --- a duplicate that waits for an unfinished twin --------------------------------------------------------------------


class Twins:
    """A record a run is indexing at revision r1, and an unfinished record with the same text."""

    @classmethod
    async def make(cls, world: World) -> Twins:
        twins = cls()
        twins.world, twins.key, twins.twin = world, await world.record(), await world.record()
        twins.text = f"the text of {twins.key} at revision r1".encode()
        twins.processor = object.__new__(EventProcessor)
        # What the twin's run stored: a pushed item's checksum also says how its bytes are read, so it isn't their plain MD5.
        read_as = await world.stored(twins.twin)
        twins.md5 = twins.processor._hash_for_dedup(
            twins.text, read_as["recordType"], read_as["mimeType"], read_as["connectorName"], read_as["recordName"],
        )
        assert await world.provider.update_node(twins.twin, RECORDS, {
            "md5Checksum": twins.md5, "virtualRecordId": f"twin-{twins.twin}", "processingStartedAt": get_epoch_timestamp_in_ms(),
        })
        twins.read = {**await world.stored(twins.key), "_key": twins.key}  # what the run read when it began
        twins.processor.logger, twins.processor.graph_provider, twins.processor.config_service = LOG, world.provider, MagicMock()
        twins.processor._resolve_write_collection = lambda _doc: "records"
        twins.processor._twin_connector_gone = AsyncMock(return_value=False)
        twins.processor._twin_shares_parser = AsyncMock(return_value=True)
        return twins

    async def run(self) -> bool:
        """The run's duplicate check. True when it left the record waiting for the twin, False when it was refused."""
        with for_org(self.world.org, job="replaced-content-test"):
            try:
                return (await self.processor._check_duplicate_by_md5(self.text, self.read)).skip_indexing
            except SupersededRun:
                return False

    async def finish_twin(self) -> int:
        assert await self.world.provider.update_node(self.twin, RECORDS, {"indexingStatus": COMPLETED, "hasIndexedCopy": True})
        with for_org(self.world.org, job="replaced-content-test"):
            return await self.world.provider.update_queued_duplicates_status(self.twin, COMPLETED, f"twin-{self.twin}", run_md5=self.md5)


async def content_changed_before_the_checksum_is_stored(world: World) -> None:
    for change in (world.take_content_away, world.replace_content):
        twins = await Twins.make(world)
        await change(twins.key)
        before = await world.stored(twins.key)

        waits = await twins.run()

        assert await twins.finish_twin() == 0, change.__name__
        assert not await world.searchable(twins.key), change.__name__
        assert not waits, change.__name__
        assert await world.stored(twins.key) == before, change.__name__


async def an_old_blank_text_leaves_the_new_checksum(world: World) -> None:
    twins = await Twins.make(world)
    twins.read["md5Checksum"], twins.text = "of an earlier text", b""
    await world.replace_content(twins.key)
    assert await world.provider.update_node(twins.key, RECORDS, {"md5Checksum": "of the new text"})

    assert not await twins.run()

    assert (await world.stored(twins.key))["md5Checksum"] == "of the new text"


async def content_changed_before_the_record_waits(world: World) -> None:
    for change in (world.take_content_away, world.replace_content):
        twins = await Twins.make(world)

        async def meanwhile(*_: object, key: str = twins.key, change: Any = change) -> bool:  # noqa: ANN401
            await change(key)
            return True

        twins.processor._twin_shares_parser = meanwhile

        assert not await twins.run(), change.__name__

        stored = await world.stored(twins.key)
        if change == world.take_content_away:
            assert stored["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value  # not waiting for content it has not got
        assert await twins.finish_twin() == 0, change.__name__
        assert not await world.searchable(twins.key), change.__name__


async def content_changed_while_the_twin_completes_it(world: World) -> None:
    """The waiting copies are read, then written: the write looks at the content again."""
    twins = await Twins.make(world)
    assert await twins.run()
    promote = world.provider._promote_queued_copies

    async def meanwhile(*args: object, **kwargs: object) -> int:
        await world.replace_content(twins.key)
        return await promote(*args, **kwargs)

    with patch.object(world.provider, "_promote_queued_copies", meanwhile):
        assert await twins.finish_twin() == 0

    stored = await world.stored(twins.key)
    assert stored["indexingStatus"] == ProgressStatus.QUEUED.value
    assert not is_searchable_record(stored)


async def the_twin_is_indexed_again_while_it_completes_others(world: World) -> None:
    """Its checksum is of the new text, the virtual record its earlier run handed over holds the old one."""
    twins = await Twins.make(world)
    assert await twins.run()
    for again in (
        {"indexingStatus": ProgressStatus.IN_PROGRESS.value},
        {"indexingStatus": COMPLETED, "virtualRecordId": f"newer-{twins.twin}"},
    ):
        assert await world.provider.update_node(twins.twin, RECORDS, again)
        with for_org(world.org, job="replaced-content-test"):
            assert await world.provider.update_queued_duplicates_status(twins.twin, COMPLETED, f"twin-{twins.twin}", run_md5=twins.md5) == 0, again
        assert not await world.searchable(twins.key), again


async def a_copy_its_twin_completes_names_the_revision_it_holds(world: World) -> None:
    """Without it, a later failed run of the same text would take the copy for one of replaced content."""
    twins = await Twins.make(world)
    assert await twins.run()

    assert await twins.finish_twin() == 1

    stored = await world.stored(twins.key)
    assert stored["indexedRevisionId"] == stored["externalRevisionId"] == "r1"


async def access_changed_while_it_waits(world: World) -> None:
    """The content is the same, so the copy completes; who may read it is the record's own and stays as changed."""
    twins = await Twins.make(world)
    assert await world.provider.update_node(twins.key, RECORDS, {"accessRule": AccessRule.OPEN.value, "isShared": True})
    assert await twins.run()
    assert await world.provider.update_node(twins.key, RECORDS, {"accessRule": AccessRule.RESTRICTED.value, "isShared": False})

    assert await twins.finish_twin() == 1

    stored = await world.stored(twins.key)
    assert is_searchable_record(stored)
    assert stored["virtualRecordId"] == f"twin-{twins.twin}"
    assert (stored["accessRule"], stored["isShared"]) == (AccessRule.RESTRICTED.value, False)


# --- every other connector --------------------------------------------------------------------------------------------


async def another_connector_completes_as_before(world: World) -> None:
    key = await world.record(OTHER)
    run = Run(world, key, OTHER)
    await world.replace_content(key)

    assert await run.finish()

    assert await world.searchable(key)


async def another_connector_is_judged_by_its_status(world: World) -> None:
    key = await world.record(OTHER)
    assert await world.provider.update_node(
        key, RECORDS, {"indexingStatus": COMPLETED, "hasIndexedCopy": True, "storageDocumentId": None},
    )

    unindex = await deindex(world, key)

    assert await world.searchable(key)
    unindex.assert_not_awaited()


CASES = (
    removed_then_the_run_ends,
    the_run_ends_then_the_handler,
    a_run_that_already_marked_it_is_undone,
    the_handler_leaves_new_content,
    replaced_during_the_run,
    unchanged_content_completes,
    a_replacement_copy_is_not_moved_to,
    an_attach_does_not_mark_replaced_content,
    content_changed_before_the_checksum_is_stored,
    an_old_blank_text_leaves_the_new_checksum,
    content_changed_before_the_record_waits,
    content_changed_while_the_twin_completes_it,
    the_twin_is_indexed_again_while_it_completes_others,
    a_copy_its_twin_completes_names_the_revision_it_holds,
    access_changed_while_it_waits,
    another_connector_completes_as_before,
    another_connector_is_judged_by_its_status,
)


def case_id(case: Any) -> str:  # noqa: ANN401
    return case.__name__
