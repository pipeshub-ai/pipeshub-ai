"""A waiting file takes over another file's indexed content only together with an index that exists.

A file whose new content has no text ends EMPTY. A file with the same bytes ends EMPTY too, without a run of its own, but it keeps its
own virtual record id: the emptied file still has the stored copy of its earlier text, and a rebuild of the vectors reads the stored copy
the id leads to. The rebuild leaves EMPTY files out as well: what is in storage for them is text they no longer have.

The runs are real ones (``RecordEventHandler``, ``EventProcessor`` and ``Processor`` over the real graph and vector store), and the rebuild
goes through ``start_vector_store_reindex``. Replaced: the download, the broker, and the write of new points in the rebuild. Shares the
world of ``waiting_file_keeps_its_index_contract`` and is run by the same two files.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import (
    Connectors,
    EventTypes,
    ExtensionTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor import data_source_entities_processor
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.services import vector_store_rebuild
from app.events.events import EventProcessor
from app.events.processor import Processor
from app.modules.indexing import keep_old_copy
from app.modules.indexing.run import IndexingPipeline
from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
from app.services.graph_db.common.record_visibility import HAS_INDEXED_COPY
from app.services.messaging.kafka.handlers import record as record_module
from app.services.messaging.kafka.handlers.record import RecordEventHandler
from app.services.vector_db.collection_locator import StaticCollectionLocator
from app.services.vector_db.strategies.per_connector_type import (
    PerConnectorTypeStrategy,
)
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from tests.integration.graph_db.waiting_file_keeps_its_index_contract import (
    COMPLETED,
    EARLIER,
    OWN,
    QUEUED,
    RECORDS,
    World,
    logger,
)
from tests.support.in_memory_config import InMemoryConfigService

EMPTY = ProgressStatus.EMPTY.value
#: A text file of one no-break space: it has bytes, so it has a checksum, and its parse finds nothing.
NO_TEXT = "\u00a0\n".encode()
NOTHING_TO_READ: dict[str, list[str]] = {"search": [], "full text": [], "grep": []}


class Service:
    """The indexing service over the world's stores, and the broker messages that were sent to it."""

    def __init__(self, world: World, *, collection_per_source: bool = False) -> None:
        self.world = world
        self.parsed: list[str] = []
        strategy = PerConnectorTypeStrategy() if collection_per_source else SingleCollectionStrategy()
        # The world has one collection; with a collection for each kind of source, the strategy alone tells the two files apart.
        registry = MagicMock(
            strategy=strategy, resolve_write_collection=MagicMock(return_value=world.collection),
            list_managed_collections=AsyncMock(return_value=[]),
        )
        config = InMemoryConfigService()
        config.values["/services/endpoints"] = {"connectors": {"endpoint": "http://connectors.example"}}
        pipeline = IndexingPipeline(logger, config, world.graph, registry, world.vectors)
        pipeline.collection_locator = StaticCollectionLocator([world.collection])
        self.saved_block_lists = AsyncMock()
        sink = MagicMock(
            blob_storage=SimpleNamespace(
                get_record_from_storage=world.get_record_from_storage, save_reconciliation_metadata=self.saved_block_lists,
                get_reconciliation_metadata=AsyncMock(return_value={}), get_actual_content_path=AsyncMock(return_value="stored/path"),
            ),
            index=self._index, reproject_named_entities=AsyncMock(), sync_entities_for_duplicate=AsyncMock(return_value=True),
            entity_vector_store=None, swap=None,
        )
        processor = Processor(logger, config, pipeline, world.graph, {ExtensionTypes.MD.value: MarkdownItParser()}, AsyncMock(), sink)
        parse = processor.process_md_document

        def counted(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            self.parsed.append(kwargs["recordId"])
            return parse(*args, **kwargs)

        processor.process_md_document = counted  # type: ignore[method-assign]
        events = EventProcessor(logger, processor, world.graph, config, sink_orchestrator=sink, collection_strategy=strategy)
        self.handler = RecordEventHandler(logger, config, events, AsyncMock())

    async def _index(self, ctx: Any) -> None:  # noqa: ANN401
        """The write of a rebuild: the record is COMPLETED on the stored text it was given."""
        assert await self.world.graph.update_node(ctx.record.id, RECORDS, {"indexingStatus": COMPLETED, HAS_INDEXED_COPY: True})

    async def handle(self, event_type: str, payload: dict[str, Any]) -> None:
        with (
            patch.object(record_module, "generate_jwt", AsyncMock(return_value="t")),
            patch.object(record_module, "make_api_call", AsyncMock(return_value={"data": NO_TEXT})),
            # The run writes over the copy the file holds, as it does unless every consumer is known to keep the old one.
            patch.object(keep_old_copy, "swap_allowed", AsyncMock(return_value=False)),
        ):
            async for _ in self.handler.process_event(event_type, payload):
                pass

    async def saved_without_text(self, who: str) -> None:
        """The file is saved with content that has no text, and its own message is handled."""
        w = self.world
        await w.write(who, indexingStatus=QUEUED)
        stored = await w.stored(who)
        await self.handle(EventTypes.UPDATE_RECORD.value, {
            "recordId": w.ids[who], "orgId": w.org, "recordName": f"{who}.txt", "mimeType": "text/plain", "extension": "txt",
            "connectorName": stored["connectorName"], "connectorId": w.drives[who], "origin": OriginTypes.CONNECTOR.value, "recordType": "FILE",
            "version": 2, "virtualRecordId": stored.get("virtualRecordId"),
        })

    async def rebuild_vectors(self, *drives: str) -> list[str]:
        """The administrator's rebuild of the vector store: records are reset and sent, and indexing handles the messages. Returns who was sent."""
        w = self.world
        sent: list[dict[str, Any]] = []

        async def send(_topic: str, messages: list[tuple[str, dict[str, Any]]], **_: object) -> list[bool]:
            sent.extend(message for _key, message in messages)
            return [True] * len(messages)

        class EntitiesProcessor(data_source_entities_processor.DataSourceEntitiesProcessor):
            async def initialize(self, *_args: object, **_kwargs: object) -> None:
                self.org_id, self.messaging_producer = w.org, SimpleNamespace(send_messages=send)

        with (
            patch.object(vector_store_rebuild, "DataSourceEntitiesProcessor", EntitiesProcessor),
            patch.object(vector_store_rebuild, "_renew_lock_until_cancelled", lambda *_: asyncio.sleep(3600)),
            patch.object(vector_store_rebuild, "release_rebuild_lock", AsyncMock()),
        ):
            await vector_store_rebuild.start_vector_store_reindex(
                logger=logger, graph_provider=w.graph, data_store_provider=GraphDataStore(logger, w.graph), config_service=InMemoryConfigService(),
                lock=MagicMock(), redis=MagicMock(), apps=[(w.org, w.drives[who]) for who in drives],
            )
        for message in sent:
            await self.handle(message["eventType"], message["payload"])
        return [who for message in sent for who, key in w.ids.items() if key == message["payload"]["recordId"]]


async def _read_after_a_rebuild(world: World, service: Service, first: str, own: str | None) -> None:
    """What the waiting file's reader gets once the vectors are rebuilt: neither the other file's text nor the file's own earlier one."""
    ended = await world.stored("waiting")
    ids = f"the waiting file holds {ended.get('virtualRecordId')}, its own is {own}, the first file's is {first}"
    assert ended["indexingStatus"] == EMPTY, ids
    assert await world.reads() == NOTHING_TO_READ, ids
    # The waiting file's drive is reached first: of the files with one id, only the first one reached is sent.
    sent = await service.rebuild_vectors("waiting", "first")
    got = await world.reads()
    assert got == NOTHING_TO_READ, f"after the rebuild the reader of the waiting file gets {got}; {ids}"
    assert ended.get("virtualRecordId") == own, ids
    after = (await world.stored("waiting"))["indexingStatus"]
    assert (sent, after) == ([], EMPTY), f"an EMPTY file is neither sent nor reset; sent: {sent}, the waiting file holds {after} as its status"


@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "new"])
async def test_a_waiting_file_released_with_an_empty_result_keeps_its_own_id(world: World, indexed: bool) -> None:
    """The waiting file is QUEUED behind the first; the first file's run finds nothing and releases it."""
    service = Service(world)
    first, own = await world.index("first", EARLIER), await world.index("waiting", OWN) if indexed else None
    same = service.handler.event_processor._hash_for_dedup(NO_TEXT, "FILE", "text/plain")
    assert same, "the content has a checksum"
    await world.write("waiting", indexingStatus=QUEUED, md5Checksum=same)
    await service.saved_without_text("first")
    emptied = await world.stored("first")
    assert (emptied["indexingStatus"], emptied["virtualRecordId"], emptied["md5Checksum"]) == (EMPTY, first, same)
    assert service.parsed == [world.ids["first"]], "the waiting file is not parsed"
    await _read_after_a_rebuild(world, service, first, own)


@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "new"])
async def test_a_file_saved_with_the_content_of_an_emptied_file_keeps_its_own_id(world: World, indexed: bool) -> None:
    """The first file has ended EMPTY before the second one's message is handled: the second takes the result over at once."""
    service = Service(world)
    first, own = await world.index("first", EARLIER), await world.index("waiting", OWN) if indexed else None
    await service.saved_without_text("first")
    await service.saved_without_text("waiting")
    assert service.parsed == [world.ids["first"]], "the second file is not parsed"
    await _read_after_a_rebuild(world, service, first, own)


async def test_a_file_of_another_collection_does_not_take_an_emptied_files_id(world: World) -> None:
    """With a collection for each kind of source, the second file runs itself and would only take over the id."""
    service = Service(world, collection_per_source=True)
    first, own = await world.index("first", EARLIER), await world.index("waiting", OWN)
    await world.write("waiting", connectorName=Connectors.DROPBOX.value)
    await service.saved_without_text("first")
    await service.saved_without_text("waiting")
    assert service.parsed == [world.ids["first"], world.ids["waiting"]], "each file is parsed"
    await _read_after_a_rebuild(world, service, first, own)


async def test_a_rebuild_leaves_an_empty_file_out_whatever_id_it_holds(world: World) -> None:
    """An EMPTY file from before, which holds the first file's id; the first file is indexed and is rebuilt as ever."""
    service = Service(world)
    first = await world.index("first", EARLIER)
    await world.write("waiting", indexingStatus=EMPTY, virtualRecordId=first, **{HAS_INDEXED_COPY: False})
    assert await world.reads() == NOTHING_TO_READ
    sent = await service.rebuild_vectors("waiting", "first")
    got = await world.reads()
    assert got == NOTHING_TO_READ, f"after the rebuild the reader of the EMPTY file gets {got}"
    ended = {who: (await world.stored(who))["indexingStatus"] for who in world.ids}
    assert (sent, ended) == (["first"], {"first": COMPLETED, "waiting": EMPTY})
