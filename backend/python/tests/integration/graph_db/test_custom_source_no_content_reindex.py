"""A pushed item without content stays as its first push left it, however it is asked to be indexed again.

The push and the indexing handler run against a real store. The connector service is stood in for by the answer it
gives for an item with no stored content.
"""
from __future__ import annotations

import contextlib
import dataclasses
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import EventTypes
from app.connectors.api.router import mark_user_forced_reindex
from app.connectors.core.registry.connector_registry import _org_app_edge
from app.connectors.sources.custom_source.model import SOURCE_TYPE, Body, Content
from app.core.org_context import for_org
from app.modules.indexing import replaced_content
from app.modules.indexing.record_republish import record_event
from app.modules.pipeline.parse_now import ParseNow, parse_now_event
from app.services.graph_db.common.utils import taxonomy_refs_from_links
from app.services.messaging.kafka.handlers import record as record_handler
from app.utils.api_call import ApiCallError
from tests.integration.graph_db.test_custom_source_writer import (
    Source,
    as_indexed,
    box,
    doc,
    s,  # noqa: F401 - the fixture: a source on each store
    without_text,
)
from tests.support.record_handler import make_record_handler

if TYPE_CHECKING:
    from app.connectors.sources.custom_source.model import Change

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

STATUSES = ("indexingStatus", "parsingStatus", "extractionStatus", "reason")


def bare(external_id: str, version: int = 1) -> Change:
    """An item with a title and nothing to index."""
    return dataclasses.replace(doc(external_id, "ann", version=version), content=Content(title=external_id, body=Body("none", reason="no_text")))


async def topics_of(s: Source, key: str) -> list:  # noqa: F811
    links = await s.provider.get_record_taxonomy_links([key], include_departments=True)
    return taxonomy_refs_from_links(links).get(key, [])


async def set_up(s: Source) -> None:  # noqa: F811
    await s.provider.batch_update_nodes([{"_key": s.conn, "id": s.conn, "type": SOURCE_TYPE}], C.APPS.value)
    await s.provider.batch_create_edges([_org_app_edge(s.org, s.conn, 1)], C.ORG_APP_RELATION.value)
    await s.writer.apply(s.ctx, [box("box")])
    await s.open_doors()  # who is granted an item can then open it, so a refusal below is about the grant


def statuses(record: dict) -> dict:
    return {name: record.get(name) for name in STATUSES}


async def first_push(s: Source, external_id: str) -> str:  # noqa: F811
    await s.writer.apply(s.ctx, [bare(external_id)])
    s.sent()
    return s.id("item", external_id)


def paid_results() -> AsyncMock:
    @contextlib.asynccontextmanager
    async def purge(*_: object):  # noqa: ANN202
        yield True

    return AsyncMock(refresh_purge=purge, refresh_state=AsyncMock(return_value="open"))


class Indexing:
    """The real handler over the real store. ``fetched`` counts what it asked the connector service for."""

    def __init__(self, s: Source) -> None:  # noqa: F811
        self.s, self.released, self.parsed, self.raised = s, [], 0, []

        async def release(_org_id: str, record_id: str, virtual_record_id: str | None) -> None:
            if virtual_record_id:
                self.released.append(virtual_record_id)
                await s.provider.update_node(record_id, C.RECORDS.value, {"virtualRecordId": None})

        async def on_event(*_: object, **__: object):  # noqa: ANN202
            self.parsed += 1
            return
            yield

        self.fetch = AsyncMock(side_effect=ApiCallError("This item has no stored content", status_code=404))
        config = AsyncMock()
        config.get_config.return_value = {"connectors": {"endpoint": "http://connectors.invalid"}}
        config.get_redis_config.side_effect = ConnectionError("no Redis here")
        self.handler = make_record_handler(config_service=config)
        processor = self.handler.event_processor
        processor.graph_provider = s.provider
        processor.stage_ingress = None
        processor.processor = SimpleNamespace(graph_provider=s.provider, _release_skipped_content=release)
        processor.on_event = MagicMock(side_effect=on_event)

    async def handle(self, event_type: str, payload: dict) -> None:
        with (
            for_org(self.s.org, job="no-content-test"),
            patch.object(record_handler, "make_api_call", self.fetch),
            patch.object(record_handler, "generate_jwt", AsyncMock(return_value="token")),
            patch.object(record_handler.paid_cache_access, "paid_cache_for", MagicMock(return_value=paid_results())),
        ):
            try:
                async for _ in self.handler.process_event(event_type, {**payload, "is_final_failure": True}):
                    pass
            except Exception as raised:  # noted, and every case says whether there may be any
                if type(raised) is AssertionError:
                    raise
                self.raised.append(raised)


async def asked_again(s: Source, key: str, entrance: str) -> tuple[str, dict]:  # noqa: F811
    """The event each way of asking again publishes, and the record as it waits for it."""
    record = await s.provider.get_document(key, C.RECORDS.value)
    if entrance == "recovery":
        event = record_event(record, record_key=key, connector_id=s.conn)
    else:
        await s.processor.reindex_existing_records([await s.provider.get_record_by_id(key)])
        [(event_type, payload)] = s.sent()
        if entrance == "force":
            mark_user_forced_reindex({"topic": "record-events", "payload": payload})
        event = (event_type, payload)
    await s.provider.batch_update_nodes([{"_key": key, "id": key, "indexingStatus": "QUEUED"}], C.RECORDS.value)
    return event


@pytest.mark.parametrize("failed_before", [False, True], ids=["as-pushed", "failed-before"])
@pytest.mark.parametrize("entrance", ["reindex", "force", "recovery"])
async def test_an_item_without_content_ends_as_its_first_push_left_it(
    s: Source, entrance: str, failed_before: bool,  # noqa: F811
) -> None:
    await set_up(s)
    key = await first_push(s, "bare")
    pushed = statuses(await s.record("bare"))
    assert pushed["indexingStatus"] == "AUTO_INDEX_OFF"
    if failed_before:
        await s.provider.batch_update_nodes([{
            "_key": key, "id": key, "indexingStatus": "FAILED", "extractionStatus": "FAILED",
            "reason": "We couldn't index this file.",
        }], C.RECORDS.value)
    indexing = Indexing(s)

    await indexing.handle(*await asked_again(s, key, entrance))

    stored = await s.record("bare")
    assert statuses(stored) == pushed
    assert stored["recordName"] == "bare"
    indexing.fetch.assert_not_awaited()
    assert indexing.parsed == 0
    user_key, _ = s.people["ann"]
    assert key in (await s.provider.check_access(user_key, s.org, node_ids=[key])).node_ids
    assert indexing.raised == []


async def test_re_indexing_a_whole_source_fails_no_item_without_content(s: Source) -> None:  # noqa: F811
    await set_up(s)
    keys = [await first_push(s, name) for name in ("bare-1", "bare-2")]
    indexing = Indexing(s)
    await s.processor.reindex_existing_records([await s.provider.get_record_by_id(key) for key in keys])
    events = s.sent()
    assert len(events) == 2

    for event in events:
        await indexing.handle(*event)

    assert {(await s.provider.get_document(key, C.RECORDS.value))["indexingStatus"] for key in keys} == {"AUTO_INDEX_OFF"}
    assert indexing.raised == []


@pytest.mark.parametrize("removal_first", [True, False])
async def test_text_taken_away_and_then_re_indexed_leaves_nothing_of_it(s: Source, removal_first: bool) -> None:  # noqa: F811
    """Whether the re-index is worked before or after the clean-up the push itself asked for."""
    await set_up(s)
    await s.writer.apply(s.ctx, [doc("doc", "ann")])
    key = s.id("item", "doc")
    await as_indexed(s, "doc", f"old-{key}")
    topic = f"topic-{key}"
    await s.provider.batch_upsert_nodes([{"_key": topic, "id": topic, "name": "old words", "orgId": s.org}], C.TOPICS.value)
    await s.provider.batch_create_edges(
        [{"_from": f"{C.RECORDS.value}/{key}", "_to": f"{C.TOPICS.value}/{topic}", "createdAtTimestamp": 1}],
        C.BELONGS_TO_TOPIC.value,
    )
    assert await topics_of(s, key)
    await s.writer.apply(s.ctx, [without_text("doc", 2)])
    # The push lets go of the copy and asks for its removal; the re-index may be worked before that, or after.
    [removal] = [(e, p) for e, p in s.sent() if e == "deindexRecord"]
    indexing = Indexing(s)

    again = await asked_again(s, key, "reindex")
    for event in (removal, again) if removal_first else (again, removal):
        await indexing.handle(*event)

    stored = await s.record("doc")
    assert stored["indexingStatus"] == "AUTO_INDEX_OFF"
    assert stored.get("virtualRecordId") is None
    assert indexing.released == [f"old-{key}"]
    assert not await topics_of(s, key)
    indexing.fetch.assert_not_awaited()
    assert indexing.raised == []


async def test_text_arriving_while_the_item_is_looked_at_is_left_to_its_own_event(s: Source) -> None:  # noqa: F811
    await set_up(s)
    key = await first_push(s, "bare")
    event = await asked_again(s, key, "reindex")
    indexing, real, sent = Indexing(s), replaced_content.remove_from_search, []

    async def text_arrives_first(graph: Any, record_id: str) -> bool:  # noqa: ANN401
        await s.writer.apply(s.ctx, [doc("bare", "ann", version=2, text="now there is text")])
        sent.extend(s.sent())
        return await real(graph, record_id)

    with patch.object(record_handler, "remove_from_search", text_arrives_first):
        await indexing.handle(*event)

    stored = await s.record("bare")
    assert stored["storageDocumentId"]
    assert stored["indexingStatus"] != "AUTO_INDEX_OFF"
    [own] = [(e, p) for e, p in sent if e in (EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value)]
    indexing.fetch.side_effect = None
    indexing.fetch.return_value = {"data": b"now there is text"}
    await indexing.handle(*own)
    assert indexing.parsed == 1
    assert indexing.raised == []


async def test_a_file_still_waiting_to_be_confirmed_is_indexed_when_it_arrives(s: Source) -> None:  # noqa: F811
    await set_up(s)
    key = await first_push(s, "bare")
    with_file = dataclasses.replace(
        doc("bare", "ann", version=2), content=Content(title="bare", body=Body("ref", ref="later")),
    )
    refused = await s.writer.apply(s.ctx, [with_file])  # not confirmed: the source does not know it
    assert refused and s.sent() == []
    indexing = Indexing(s)
    await indexing.handle(*await asked_again(s, key, "reindex"))
    assert (await s.record("bare"))["indexingStatus"] == "AUTO_INDEX_OFF"

    s.content.refs[(s.org, s.conn, key, "later")] = "upload-later"
    from app.services.graph_db.ingest_rows import UploadRow

    async with s.content.store.transaction() as tx:
        await tx.add_ingest_uploads(s.org, [UploadRow(
            s.org, s.conn, "upload-later", key, "ready", 1, 1, document_id="upload-later")])
    await s.writer.apply(s.ctx, [with_file])
    [own] = [(e, p) for e, p in s.sent() if e in (EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value)]
    indexing.fetch.side_effect = None
    indexing.fetch.return_value = {"data": b"%PDF"}

    await indexing.handle(*own)

    assert indexing.parsed == 1
    assert indexing.raised == []


async def test_a_file_that_should_be_there_and_is_not_still_fails(s: Source) -> None:  # noqa: F811
    await set_up(s)
    await s.writer.apply(s.ctx, [doc("doc", "ann")])
    key = s.id("item", "doc")
    s.sent()
    indexing = Indexing(s)

    await indexing.handle(*await asked_again(s, key, "reindex"))

    indexing.fetch.assert_awaited()
    assert indexing.raised
    assert (await s.record("doc"))["indexingStatus"] == "FAILED"


async def parse_now(s: Source, key: str, user: str | None = None) -> tuple[str, dict]:  # noqa: F811
    """The event a read of a record that is not indexed sends."""
    record = await s.provider.get_document(key, C.RECORDS.value)
    message = parse_now_event(key, record, s.org, user or s.people["ann"][1])
    return message["eventType"], message["payload"]


async def assessed(s: Source, key: str) -> tuple[bool, str]:  # noqa: F811
    record = await s.provider.get_document(key, C.RECORDS.value)
    return await ParseNow(MagicMock(), MagicMock()).assess(s.provider, record)


async def test_a_reader_of_an_item_without_content_is_told_it_is_empty_until_text_comes(s: Source) -> None:  # noqa: F811
    await set_up(s)
    key = await first_push(s, "bare")
    pushed = statuses(await s.record("bare"))
    indexing = Indexing(s)
    # Until a read has asked, the reader is told the push's status; it is the request that finds there is nothing.
    assert await assessed(s, key) == (True, "AUTO_INDEX_OFF")

    await indexing.handle(*await parse_now(s, key))

    assert statuses(await s.record("bare")) == pushed
    assert await assessed(s, key) == (False, "EMPTY")
    indexing.fetch.assert_not_awaited()

    await s.writer.apply(s.ctx, [doc("bare", "ann", version=2, text="now there is text")])
    await s.provider.batch_update_nodes([{"_key": key, "id": key, "indexingStatus": "AUTO_INDEX_OFF"}], C.RECORDS.value)

    assert (await assessed(s, key))[0]
    assert indexing.raised == []


async def test_text_arriving_before_the_reader_is_answered_is_not_called_empty(s: Source) -> None:  # noqa: F811
    await set_up(s)
    key = await first_push(s, "bare")
    event = await parse_now(s, key)
    indexing, real = Indexing(s), replaced_content.remove_from_search

    async def text_arrives_first(graph: Any, record_id: str) -> bool:  # noqa: ANN401
        await s.writer.apply(s.ctx, [doc("bare", "ann", version=2, text="now there is text")])
        return await real(graph, record_id)

    with patch.object(record_handler, "remove_from_search", text_arrives_first):
        await indexing.handle(*event)

    assert (await assessed(s, key))[1] != "EMPTY"
    assert indexing.raised == []


async def test_a_reader_without_access_changes_nothing(s: Source) -> None:  # noqa: F811
    await set_up(s)
    key = await first_push(s, "bare")
    await s.provider.batch_update_nodes([{"_key": key, "id": key, "reason": "as it was"}], C.RECORDS.value)
    before = await s.record("bare")
    indexing = Indexing(s)

    await indexing.handle(*await parse_now(s, key, user=s.people["cat"][1]))

    assert await s.record("bare") == before
    indexing.fetch.assert_not_awaited()
    assert indexing.raised == []


async def test_a_release_without_content_ends_as_any_connectors_does(s: Source) -> None:  # noqa: F811
    await set_up(s)
    release = bare("v1")
    await s.writer.apply(s.ctx, [dataclasses.replace(release, content=dataclasses.replace(release.content, type="release"))])
    s.sent()
    key = s.id("item", "v1")
    indexing = Indexing(s)

    await indexing.handle(*await asked_again(s, key, "reindex"))

    assert (await s.record("v1"))["indexingStatus"] == "COMPLETED"
    indexing.fetch.assert_not_awaited()
    assert indexing.raised == []


async def test_a_copy_waiting_behind_an_item_without_content_gets_its_turn(s: Source) -> None:  # noqa: F811
    await set_up(s)
    key, waiting = await first_push(s, "bare"), await first_push(s, "twin")
    same = {"md5Checksum": f"same-{key}", "sizeInBytes": 3}
    await s.provider.batch_update_nodes(
        [{"_key": key, "id": key, **same}, {"_key": waiting, "id": waiting, **same, "indexingStatus": "QUEUED"}],
        C.RECORDS.value,
    )
    indexing = Indexing(s)

    await indexing.handle(*await asked_again(s, key, "reindex"))

    assert waiting in str(indexing.handler.producer.mock_calls)
    assert indexing.raised == []
