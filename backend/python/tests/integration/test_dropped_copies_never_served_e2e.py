"""A copy a record was taken off (``drop_indexed_copies``) is never served again, whatever was queued before the drop.

The world of ``test_duplicate_copies_found_by_real_search_e2e.py``: a real graph and a real Qdrant, real search and grep.
U1 owns records on connector K1; ten of them share their copy with a record of U2 on K2, ten have no twin. Dropping the ones
without a twin leaves points in the vector store that no record holds: they are served to nobody, on each search route, with
the scope fields read or not, before and after the orphan sweep takes them. Dropping U2's twins changes nothing for U1.

  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 QDRANT_IT_HOST=localhost \
    QDRANT_IT_PORT=6343 pytest tests/integration/test_dropped_copies_never_served_e2e.py -m integration
"""
from __future__ import annotations

import dataclasses
import json
import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
)
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.base.user_access import STATUS_REVOKED, UserConnection
from app.connectors.sources.notion import connector as notion_module
from app.connectors.sources.notion.connector import _READ_REFUSALS, NotionConnector
from app.connectors.sources.notion.per_user import acting_as
from app.core import org_context
from app.ee.permission_sync.notion_per_user import user_grant
from app.indexing_main import (
    _orphan_kept_until,
    _orphan_sweep_cursor,
    _sweep_orphaned_virtual_record_mappings,
)
from app.models.entities import (
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.modules.indexing import run as run_module
from app.modules.indexing.connector_off_events import INDEXED_REVISION_FIELD
from app.modules.indexing.run_copy import RecordLeftCopy
from app.modules.indexing.stored_content_cleanup import StoredContentCleanup
from app.modules.transformers import sink_orchestrator as sink_module
from app.modules.transformers.transformer import TransformContext
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.services.messaging.kafka.handlers import record as record_module
from app.services.messaging.kafka.handlers.record import RecordEventHandler
from app.services.permissions import wiring
from app.services.permissions.mode import ENV_ACL_FILTER_MODE
from app.services.permissions.service import ViewerScopeService
from app.services.permissions.serving import ServingPlanner
from app.services.permissions.structure_generation import PENDING_KEY, unclosed_writes
from app.services.vector_db import membership as membership_module
from app.services.vector_db.membership import vector_point_payload
from app.services.vector_db.models import VectorPoint
from app.services.vector_db.scope_sweep import ScopeSweep
from app.utils.api_call import ApiCallError
from tests.integration.test_duplicate_copies_found_by_real_search_e2e import (  # noqa: F401
    SPARSE,
    _attach_and_promote,
    _grep_term,
    _processor,
    _retrieval,
    _vector_search,
    _World,
    backend,
    named_entities_on,
    world,
)
from tests.support.vector_db import make_config_service

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.events.events import EventProcessor

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600), pytest.mark.usefixtures("container_filter_on")]

logger = logging.getLogger("dropped-copies-search-it")
RECORDS = CollectionNames.RECORDS.value
MAPPINGS = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
FAILED = ProgressStatus.FAILED.value


@pytest.fixture(autouse=True)
def quick_confirming_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_module, "EMPTY_CONFIRM_DELAY_SECONDS", 0)
    monkeypatch.setattr(membership_module, "EMPTY_CONFIRM_DELAY_SECONDS", 0)


async def _doc(w: _World, record_id: str) -> dict[str, Any]:
    doc = await w.graph.get_document(record_id, RECORDS, raise_on_error=True)
    assert doc
    return doc


def _entities(w: _World) -> tuple[DataSourceEntitiesProcessor, list[dict]]:
    """The connectors service's processor over the world's graph; what it sends ends in the list."""
    events: list[dict] = []

    async def send(_topic: str, messages: list) -> list[bool]:
        events.extend(event for _key, event in messages)
        return [True] * len(messages)

    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, w.graph),
                                          ConfigurationService(logger, InMemoryKeyValueStore(logger)))

    async def send_one(_topic: str, event: dict, **_: object) -> bool:
        events.append(event)
        return True

    processor.org_id, processor.messaging_producer = w.org_id, MagicMock(send_messages=send, send_message=send_one)
    processor._access_changed = AsyncMock()
    return processor, events


async def _drop(w: _World, record_ids: list[str], connector_id: str) -> list[str]:
    """Drop the records and deliver the membership syncs it sent; the virtual records they were for."""
    processor, events = _entities(w)
    await processor.drop_indexed_copies([Record.from_arango_base_record(await _doc(w, i)) for i in record_ids], connector_id)
    vrids = [e["payload"]["virtualRecordId"] for e in events if e["eventType"] == EventTypes.SYNC_VECTOR_MEMBERSHIP.value]
    for vrid in vrids:
        await w.pipeline.sync_vector_membership(vrid)
    return vrids


async def _points(w: _World, vrid: str, *, membership: bool = False) -> dict[str, str]:
    """The vector points of a virtual record: id -> payload, without the membership and scope fields unless asked for."""
    page = await w.vectors.scroll(w.collection, await w.vectors.filter_collection(must={"orgId": w.org_id, "virtualRecordId": vrid}), limit=100)
    return {str(p.id): json.dumps(p.payload if membership else {k: p.payload.get(k) for k in ("page_content", "metadata")},
                                  sort_keys=True) for p in page.points}


async def _served(w: _World, user: str) -> dict[str, set[str]]:
    """Everything content search and grep give the user: virtual record -> the records named."""
    found, out = await _vector_search(w, user)
    assert out.get("status") != "permission_check_unavailable", out
    for kind in ("attached", "promoted", "alone"):
        for vrid, record_id in (await _grep_term(w, user, f"zebracornquartz{kind}")).items():
            found.setdefault(vrid, set()).add(record_id)
    return found


async def _use_scope_fields(w: _World, monkeypatch: pytest.MonkeyPatch) -> Callable[[], Any]:
    """Serve searches from the scope stamps: a sweep stamps the points, and the returned check says a search reads them."""
    monkeypatch.setenv(ENV_ACL_FILTER_MODE, "scopes")

    async def scopes_now(self: object, org_id: str, user_key: str) -> object:
        # The viewer's scopes come from a Redis cache filled in the background; read from the graph here instead.
        return await ViewerScopeService(self._resolver, timeout_seconds=None).resolve_now(org_id, user_key)

    monkeypatch.setattr(wiring._ScopesAtUse, "scopes", scopes_now)
    monkeypatch.setattr(ServingPlanner.__init__, "__defaults__", (30.0, *ServingPlanner.__init__.__defaults__[1:]))

    async def pass_() -> None:
        for _ in range(4):
            rows = await ScopeSweep(w.graph, w.vectors, w.pipeline.collection_locator).run_once(w.org_id)
            assert not [r for r in rows if r.action == "failed"], rows
            if all(r.action in ("idle", "documents") for r in rows):
                break
        planner = _retrieval(w)._planner
        assert planner is not None
        scope_filter, _exact, reason = await planner._plan(w.org_id, w.keys[w.owner1])
        app = await w.graph.get_document(w.k1, CollectionNames.APPS.value)
        assert scope_filter is not None, (reason, rows, {k: v for k, v in app.items() if k.startswith("scope")})

    await pass_()
    return pass_


@pytest.mark.parametrize("route", ["record ids", "containers", "scope fields"])
async def test_points_no_record_holds_are_never_served(
    world: _World, route: str, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,  # noqa: F811
) -> None:
    w = world
    if route == "record ids":
        request.getfixturevalue("container_filter_off")
    if route == "scope fields" and not w.graph.serves("permission_stamp_graph"):
        return  # this store computes no scope fields, so no search reads them (its job allows no skip)
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        stamp = await _use_scope_fields(w, monkeypatch) if route == "scope fields" else None
        alone = [f for f in w.files.values() if f.copy_id is None]
        shared = [f for f in w.files.values() if f.copy_id is not None]
        before = await _served(w, w.owner1)
        assert all(before[f.vrid] == {f.twin_id} for f in w.files.values())

        assert await _drop(w, [f.twin_id for f in alone], w.k1) == []

        async def only_the_rest() -> None:
            for user in (w.owner1, w.owner2, w.nobody):
                served = await _served(w, user)
                assert not {f.vrid for f in alone} & set(served), user
                assert not {f.twin_id for f in alone} & {r for ids in served.values() for r in ids}, user
            assert {f.vrid for f in shared} <= set(await _served(w, w.owner1))

        for f in alone:
            doc = await _doc(w, f.twin_id)
            assert doc.get("contentRev") is None, "a stage job of the old content is refused by its revision"
            assert doc["virtualRecordId"] not in (None, f.vrid) and not is_searchable_record(doc)
            assert await _points(w, f.vrid), "the points are still there: only the graph keeps them out of search"
        await only_the_rest()
        if stamp is not None:
            await stamp()
            await only_the_rest()

        # The sweep takes the points nobody holds and leaves the others.
        await w.graph.batch_upsert_nodes(
            [{"id": f.vrid, "orgId": w.org_id, "documentId": f"d-{f.vrid}", "updatedAt": 1} for f in w.files.values()], MAPPINGS)
        w.ids += [f.vrid for f in w.files.values()]
        w.pipeline.stored_content = StoredContentCleanup(logger, w.graph, AsyncMock())
        _orphan_sweep_cursor.pop(w.org_id, None)
        _orphan_kept_until.clear()
        try:
            await _sweep_orphaned_virtual_record_mappings(
                graph_provider=w.graph, pipeline=w.pipeline, logger=logger, page_size=100, org_id=w.org_id)
        finally:
            await w.graph.delete_nodes([f.vrid for f in w.files.values()], MAPPINGS)
        assert [f.vrid for f in alone if await _points(w, f.vrid)] == []
        assert [f.vrid for f in shared if not await _points(w, f.vrid)] == []
        await only_the_rest()


@pytest.mark.parametrize("route", ["containers", "scope fields"])
async def test_a_dropped_twin_leaves_the_other_readers_copy_as_it_was(
    world: _World, route: str, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    w = world
    if route == "scope fields" and not w.graph.serves("permission_stamp_graph"):
        return  # this store computes no scope fields, so no search reads them (its job allows no skip)
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        stamp = await _use_scope_fields(w, monkeypatch) if route == "scope fields" else None
        files = w.copies()
        points = {f.vrid: await _points(w, f.vrid) for f in files}
        theirs = await _served(w, w.owner1)
        assert {f.vrid for f in files} <= set(await _served(w, w.owner2))

        synced = await _drop(w, [f.copy_id for f in files], w.k2)
        assert sorted(synced) == sorted(f.vrid for f in files)
        app = await w.graph.get_document(w.k1, CollectionNames.APPS.value, raise_on_error=True)
        assert unclosed_writes(app) == 0, "the write on the other holder's connector was closed"
        if stamp is not None:
            assert app.get(PENDING_KEY), "the records still on the shared copies are stamped again"

        for again in (False, True):
            assert await _served(w, w.owner2) == {}
            assert await _served(w, w.owner1) == theirs
            assert {f.vrid: await _points(w, f.vrid) for f in files} == points
            for f in files:
                assert all(w.k2 not in payload for payload in (await _points(w, f.vrid, membership=True)).values())
            if stamp is None or again:
                break
            await stamp()


# ---------------------------------------------------------------- what was queued before the drop


class _Blobs:
    """Stored content by virtual record id, as ``BlobStorage`` answers: nothing for an id that has none."""

    def __init__(self, stored: dict[str, dict]) -> None:
        self.stored = stored

    async def get_record_from_storage(self, vrid: str, _org: str, *_a: object, **_k: object) -> dict | None:
        return self.stored.get(vrid)


async def _complete(w: _World, record_id: str, vrid: str) -> None:
    """The sink's own write that ends a run."""
    [record] = (await w.graph.get_typed_records_batch([record_id], raise_on_error=True)).values()
    record.virtual_record_id = vrid
    sink = SimpleNamespace(graph_provider=w.graph, logger=logger, config_service=None, _tell_record_indexed=AsyncMock())
    with patch.object(sink_module, "notify_record_indexed", AsyncMock()):
        assert await sink_module.SinkOrchestrator._update_indexing_status(sink, TransformContext(record=record))


def _handler(w: _World, before_complete: Callable[[], Awaitable[object]] | None = None) -> tuple[RecordEventHandler, list[str]]:
    """The indexing service's handler over the world's stores. A parse writes one point of the new content under the
    virtual record ``on_event`` chose, and completes the record with the sink's write; the ids end in the list."""
    written: list[str] = []

    async def parse(*_a: object, **kwargs: Any) -> AsyncIterator[PipelineEvent]:  # noqa: ANN401
        record_id, vrid = kwargs["recordId"], kwargs["virtual_record_id"]
        written.append(vrid)
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
        await w.vectors.upsert_points(w.collection, [VectorPoint(
            id=str(uuid.uuid4()), dense_vector=[0.5, 0.5, 0.0, 0.0], sparse_vector=SPARSE,
            payload=vector_point_payload({"virtualRecordId": vrid, "orgId": w.org_id, "blockId": "n0"}, "a new reading"))])
        if before_complete is not None:
            await before_complete()
        await _complete(w, record_id, vrid)
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))

    processor: EventProcessor = _processor(w)
    host = processor.processor
    host.process_txt_document = MagicMock(side_effect=parse)
    processor.sink_orchestrator = MagicMock(blob_storage=_Blobs({
        f.vrid: {"block_containers": {"blocks": [{"index": 0, "type": "text", "format": "txt", "data": f.content.decode()}],
                                      "block_groups": []}} for f in w.files.values()}))
    config = make_config_service()
    config.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://connectors.invalid"}})
    return RecordEventHandler(logger=logger, config_service=config, event_processor=processor, producer=AsyncMock()), written


async def _deliver(
    w: _World, handler: RecordEventHandler, event_type: str, payload: dict, answer: object,
    while_downloading: Callable[[], Awaitable[object]] | None = None, *, last_attempt: bool = False,
) -> BaseException | None:
    """One delivery of the event, the connectors service answering the download with ``answer``; what it raised."""
    async def download(*_a: object, **_k: object) -> dict:
        if while_downloading is not None:
            await while_downloading()
        if isinstance(answer, BaseException):
            raise answer
        return {"data": answer}

    api = AsyncMock(side_effect=download)
    with patch.object(record_module, "generate_jwt", AsyncMock(return_value="t")), patch.object(record_module, "make_api_call", api):
        try:
            _ = [e async for e in handler.process_event(event_type, {**payload, "is_final_failure": last_attempt})]
        except Exception as raised:
            return raised
    return None


async def _event_of(w: _World, record_id: str, **extra: object) -> dict:
    """The payload a reindex of the record as it is stored now is published with."""
    [record] = (await w.graph.get_typed_records_batch([record_id], raise_on_error=True)).values()
    return {**DataSourceEntitiesProcessor._reindex_event_payload(record, vector_db_only=False), **extra}


def _refusal(words: str = _READ_REFUSALS[0]) -> ApiCallError:
    return ApiCallError(f"API call failed: 403 {words}", status_code=403, source_reason=words)


async def _hidden(w: _World, f: Any) -> None:  # noqa: ANN401
    assert f.vrid not in await _served(w, w.owner2)
    assert not is_searchable_record(await _doc(w, f.copy_id))


@pytest.mark.parametrize("event_type", [EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value])
async def test_a_refused_read_is_final_and_leaves_the_page_hidden(world: _World, event_type: str) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        payload = await _event_of(w, f.copy_id)
        assert payload["virtualRecordId"] == f.vrid
        await _drop(w, [f.copy_id], w.k2)
        handler, written = _handler(w)
        raised = await _deliver(w, handler, event_type, payload, _refusal())
        assert raised is not None and MessageErrorClassifier.classify_by_exception(raised) == MessageErrorType.TERMINAL
        doc = await _doc(w, f.copy_id)
        assert doc["indexingStatus"] == FAILED and doc["virtualRecordId"] != f.vrid and written == []
        await _hidden(w, f)


@pytest.mark.parametrize("event_type", [EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value])
async def test_a_refused_read_leaves_a_good_copy_served_until_a_reader_is_back(world: _World, event_type: str) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        served, points = await _served(w, w.owner2), await _points(w, f.vrid, membership=True)
        assert served[f.vrid] == {f.copy_id}
        handler, written = _handler(w)
        raised = await _deliver(w, handler, event_type, await _event_of(w, f.copy_id), _refusal(_READ_REFUSALS[1]))
        assert raised is not None and MessageErrorClassifier.classify_by_exception(raised) == MessageErrorType.TERMINAL
        doc = await _doc(w, f.copy_id)
        assert doc["indexingStatus"] == FAILED and _READ_REFUSALS[1] in doc["reason"] and doc["virtualRecordId"] == f.vrid
        assert written == [] and await _points(w, f.vrid, membership=True) == points
        assert await _served(w, w.owner2) == served

        # A reader is back: their pass sends it again, once, and the new copy is theirs.
        processor, events = _entities(w)
        record = Record.from_arango_base_record(doc)
        await processor.queue_waiting_records([record], w.k2, refusals=_READ_REFUSALS)
        await processor.queue_waiting_records([record], w.k2, refusals=_READ_REFUSALS)
        [event] = events
        assert event["eventType"] == EventTypes.REINDEX_RECORD.value
        assert await _deliver(w, handler, event["eventType"], event["payload"], b"what the reader sees now") is None
        assert (await _doc(w, f.copy_id))["indexingStatus"] == "COMPLETED" and len(written) == 1


async def test_a_rebuild_from_stored_content_published_before_the_drop_fails_hidden(world: _World) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        payload = await _event_of(w, f.copy_id, vectorDbOnly=True)
        twin = await _points(w, f.vrid)
        await _drop(w, [f.copy_id], w.k2)
        handler, _written = _handler(w)
        await _deliver(w, handler, EventTypes.REINDEX_RECORD.value, payload, AssertionError("a rebuild reads no source"))
        doc = await _doc(w, f.copy_id)
        assert doc["indexingStatus"] == FAILED, doc.get("reason")
        await _hidden(w, f)
        assert await _points(w, f.vrid) == twin


async def test_a_reindex_published_before_the_drop_does_not_touch_the_twins_copy(world: _World) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        payload = await _event_of(w, f.copy_id)
        await _drop(w, [f.copy_id], w.k2)
        twin, theirs = await _points(w, f.vrid, membership=True), await _served(w, w.owner1)
        handler, written = _handler(w)
        # Its content is new, as another reader sees it.
        raised = await _deliver(w, handler, EventTypes.REINDEX_RECORD.value, payload, b"what the new reader sees")
        assert raised is None and len(written) == 1 and written[0] != f.vrid
        assert (await _doc(w, f.copy_id))["virtualRecordId"] == written[0]
        assert await _points(w, f.vrid, membership=True) == twin
        assert await _served(w, w.owner1) == theirs


# ---------------------------------------------------------------- a run that read the page before the drop


@pytest.mark.parametrize("event_type", [EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value])
@pytest.mark.parametrize("dropped", ["while downloading", "before the duplicate check", "while indexing"])
async def test_a_run_that_read_the_page_before_the_drop_cannot_finish(
    world: _World, dropped: str, event_type: str,  # noqa: F811
) -> None:
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        await _drop(w, [f.copy_id], w.k2)  # a page that waits for its first run
        payload = await _event_of(w, f.copy_id)
        drops: list[str] = []

        async def drop_once() -> None:
            if not drops:
                drops.append((await _doc(w, f.copy_id))["virtualRecordId"])
                await _drop(w, [f.copy_id], w.k2)

        handler, written = _handler(w, drop_once if dropped == "while indexing" else None)
        if dropped == "before the duplicate check":
            check = handler.event_processor._check_duplicate_by_md5

            async def dropped_then_checked(*a: object, **k: object) -> object:
                await drop_once()
                return await check(*a, **k)

            handler.event_processor._check_duplicate_by_md5 = dropped_then_checked
        raised = await _deliver(w, handler, event_type, payload, b"what everyone saw before",
                                drop_once if dropped == "while downloading" else None, last_attempt=True)
        assert isinstance(raised, RecordLeftCopy), raised
        doc = await _doc(w, f.copy_id)
        assert doc["indexingStatus"] in ("NOT_STARTED", "QUEUED"), "it costs no attempt, so the last one fails no page"
        assert drops and doc["virtualRecordId"] not in (*drops, *written) and not doc["hasIndexedCopy"]
        await _hidden(w, f)

        # The same event again reads the page anew, and that is the copy served.
        assert await _deliver(w, handler, event_type, payload, b"what the reader sees now") is None
        doc = await _doc(w, f.copy_id)
        assert is_searchable_record(doc) and doc["virtualRecordId"] == written[-1]
        assert len(written) == (2 if dropped == "while indexing" else 1) and len(set(written)) == len(written)


async def test_a_page_dropped_before_it_waits_for_a_running_twin_is_not_completed_by_it(world: _World) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        await _drop(w, [f.copy_id], w.k2)
        await w.graph.update_node(f.twin_id, RECORDS, {"indexingStatus": "IN_PROGRESS"})
        payload = {k: v for k, v in (await _event_of(w, f.copy_id)).items() if k not in ("forceReindex", "refreshPaidOutputs")}
        handler, written = _handler(w)
        check = handler.event_processor._check_duplicate_by_md5

        async def dropped_then_checked(*a: object, **k: object) -> object:
            await _drop(w, [f.copy_id], w.k2)
            return await check(*a, **k)

        handler.event_processor._check_duplicate_by_md5 = dropped_then_checked
        raised = await _deliver(w, handler, EventTypes.NEW_RECORD.value, payload, f.content)
        assert isinstance(raised, RecordLeftCopy), raised
        await w.graph.update_node(f.copy_id, RECORDS, {"indexingStatus": "QUEUED"})
        await w.graph.update_node(f.twin_id, RECORDS, {"indexingStatus": "COMPLETED"})
        assert await w.graph.update_queued_duplicates_status(f.twin_id, "COMPLETED", f.vrid, run_md5=(await _doc(w, f.twin_id))["md5Checksum"]) == 0
        assert written == []
        await _hidden(w, f)


async def test_a_page_dropped_while_it_is_attached_to_a_twin_is_not_completed(world: _World) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        await _drop(w, [f.copy_id], w.k2)
        payload = {k: v for k, v in (await _event_of(w, f.copy_id)).items() if k not in ("forceReindex", "refreshPaidOutputs")}
        theirs = await _points(w, f.vrid)
        handler, written = _handler(w)
        attached: list[str] = []

        async def drop_when_attached(_doc_: dict) -> None:
            attached.append((await _doc(w, f.copy_id))["virtualRecordId"])
            await _drop(w, [f.copy_id], w.k2)

        handler.event_processor._sync_entities_for_attached_copy = drop_when_attached
        raised = await _deliver(w, handler, EventTypes.NEW_RECORD.value, payload, f.content)
        assert attached == [f.vrid], "the page was on its twin's copy when it was dropped"
        assert isinstance(raised, RecordLeftCopy), raised
        doc = await _doc(w, f.copy_id)
        assert doc["virtualRecordId"] != f.vrid and not doc["hasIndexedCopy"] and written == []
        await _hidden(w, f)
        assert await _points(w, f.vrid) == theirs


# ---------------------------------------------------------------- nothing completes a dropped page from what it held


async def test_a_dropped_page_is_not_completed_by_its_twin(world: _World) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        await _drop(w, [f.copy_id], w.k2)
        await w.graph.update_node(f.copy_id, RECORDS, {"indexingStatus": ProgressStatus.QUEUED.value})
        promoted = await w.graph.update_queued_duplicates_status(f.twin_id, "COMPLETED", f.vrid, run_md5=(await _doc(w, f.twin_id))["md5Checksum"])
        assert promoted == 0
        assert (await _doc(w, f.copy_id))["indexingStatus"] == ProgressStatus.QUEUED.value
        await _hidden(w, f)


async def test_a_dropped_page_over_the_page_limit_keeps_no_index(world: _World) -> None:  # noqa: F811
    from types import SimpleNamespace

    from app.modules.indexing.page_limit import _keep_eligible

    w = world

    names_the_bytes = _handler(w)[0].event_processor.stored_copy_is_of

    async def has_points(_org: str, vrid: str) -> bool:
        return bool(await _points(w, vrid))

    async def eligible(record_id: str) -> bool:
        doc = await _doc(w, record_id)
        return await _keep_eligible(SimpleNamespace(
            snapshot=doc, content_rev=doc.get("contentRev"), md5=doc.get("md5Checksum"), org_id=w.org_id, record_id=record_id,
            host=SimpleNamespace(
                vrid_has_stored_content=has_points, vrid_has_points=has_points, stored_copy_is_of=names_the_bytes)))

    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        assert await eligible(f.copy_id) is True
        await _drop(w, [f.copy_id], w.k2)
        assert await eligible(f.copy_id) is False


@pytest.mark.parametrize("switched", ["connector off then on", "indexing turned back on"])
async def test_switching_off_and_on_does_not_bring_the_copy_back(world: _World, switched: str) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        await _attach_and_promote(w)
        f = w.copies()[0]
        await w.graph.update_node(f.copy_id, RECORDS, {"externalRevisionId": "v1", INDEXED_REVISION_FIELD: "v1"})
        published_before = await _event_of(w, f.copy_id)
        handler, _ = _handler(w)
        if switched == "indexing turned back on":
            await w.graph.update_node(f.copy_id, RECORDS, {"indexingStatus": "AUTO_INDEX_OFF"})
        await _drop(w, [f.copy_id], w.k2)
        await _hidden(w, f)
        if switched == "connector off then on":
            assert not (await _doc(w, f.copy_id)).get(INDEXED_REVISION_FIELD)
            await w.graph.update_node(w.k2, CollectionNames.APPS.value, {"isActive": False})
            await _deliver(w, handler, EventTypes.UPDATE_RECORD.value, published_before, AssertionError("nothing is read while off"))
            assert (await _doc(w, f.copy_id))["indexingStatus"] == "AUTO_INDEX_OFF"
            await w.graph.update_node(w.k2, CollectionNames.APPS.value, {"isActive": True})
            await _hidden(w, f)
        await w.graph.update_node(f.copy_id, RECORDS, {"indexingStatus": ProgressStatus.QUEUED.value})
        payload = await _event_of(w, f.copy_id)
        assert payload["virtualRecordId"] != f.vrid
        assert await _deliver(w, handler, EventTypes.REINDEX_RECORD.value, payload, _refusal()) is not None
        assert (await _doc(w, f.copy_id))["indexingStatus"] == FAILED
        await _hidden(w, f)


# ---------------------------------------------------------------- the Notion connector over a real graph


def _notion(w: _World, *, licensed: bool = True) -> NotionConnector:
    """A per-person Notion connector over the world's K2, licensed or not; a read answers "content"."""
    processor, _events = _entities(w)
    processor.skips_permission_writes = AsyncMock(return_value=not licensed)
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"sync": {"accessMode": "per_user"}})
    connector = NotionConnector(
        logger=logger, data_entities_processor=processor, data_store_provider=processor.data_store_provider,
        config_service=config, connector_id=w.k2, scope="team", created_by="admin")
    connector.workspace_id = "ws-1"
    connector._stream_record_once = AsyncMock(return_value="content")
    return connector


async def test_a_page_is_read_only_while_somebody_holds_it(world: _World) -> None:  # noqa: F811
    w = world
    reader = UserConnection(user_id=w.owner2, email=f"{w.owner2}@example.com", token="t", source_user_id="n-u2",
                            source_email=f"{w.owner2}@example.com", workspace_id="ws-1", connected_at=1)
    connections = AsyncMock(return_value=[reader])
    with org_context.for_org(w.org_id, job="dropped-copies-it"), patch(f"{notion_module.__name__}.list_connections", connections):
        record = Record.from_arango_base_record(await _doc(w, w.copies()[0].copy_id))
        assert await _notion(w).stream_record(record) == "content"
        for lapsed in ([dataclasses.replace(reader, status=STATUS_REVOKED)], []):  # inactive, removed
            connections.return_value = lapsed
            connector = _notion(w)
            with pytest.raises(HTTPException) as refused:
                await connector.stream_record(record)
            assert refused.value.status_code == 403 and refused.value.detail == _READ_REFUSALS[1]
            connector._stream_record_once.assert_not_awaited()
            assert await _notion(w, licensed=False).stream_record(record) == "content"
        connections.return_value = [reader]  # connected again, so only the missing grant refuses
        await w.graph.batch_delete_edges([{
            "from_id": w.keys[w.owner2], "from_collection": CollectionNames.USERS.value, "to_id": record.id, "to_collection": RECORDS,
        }], collection=CollectionNames.PERMISSION.value)
        connector = _notion(w)
        with pytest.raises(HTTPException) as refused:
            await connector.stream_record(record)
        assert refused.value.status_code == 403
        connector._stream_record_once.assert_not_awaited()
        assert await _notion(w, licensed=False).stream_record(record) == "content"


@pytest.mark.parametrize("waiting", ["QUEUED", "IN_PROGRESS"])
async def test_the_switch_does_not_wait_for_indexing_and_takes_the_page_off_its_copy(world: _World, waiting: str) -> None:  # noqa: F811
    w = world
    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        busy, before = f"page-{w.k2}", f"v-old-{w.k2}"
        w.ids.append(busy)
        await w.graph.batch_upsert_records([WebpageRecord(
            id=busy, org_id=w.org_id, record_name="row", record_type=RecordType.WEBPAGE, external_record_id="x-row",
            external_revision_id="t1", version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.NOTION,
            connector_id=w.k2, mime_type="application/blocks", weburl="https://source.example/row", indexing_status="COMPLETED")])
        await w.graph.update_node(busy, RECORDS, {
            "indexingStatus": waiting, "virtualRecordId": before, "hasIndexedCopy": True,
            "classifyOwed": True, "owedSince": 1, "contentRev": "old"})
        connector = _notion(w)
        group = RecordGroup(
            org_id=w.org_id, name="ws", external_group_id="ws-1", connector_name=Connectors.NOTION, connector_id=w.k2,
            group_type=RecordGroupType.NOTION_WORKSPACE, permission_model=PermissionModel.RECORD_GROUP_LEVEL, inherit_permissions=True)
        connector.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=group)
        connector.data_entities_processor.on_new_record_groups = AsyncMock()
        await connector._prepare_per_user_workspace()
        assert group.permission_model == PermissionModel.RECORD_LEVEL
        after = await w.graph.get_document(busy, RECORDS)
        # Neither the run nor its enrichment has anything left to finish on.
        assert after["virtualRecordId"] != before and after["hasIndexedCopy"] is False and after["indexingStatus"] == "NOT_STARTED"
        assert all(after.get(name) is None for name in ("contentRev", "classifyOwed", "owedSince"))


@pytest.mark.parametrize("revision", ["t1", "t1|view:2"], ids=["unchanged", "a newer mark"])
async def test_a_stored_page_its_first_reader_walks_is_sent_once(world: _World, revision: str) -> None:  # noqa: F811
    w = world

    def page(stored_revision: str) -> WebpageRecord:
        return WebpageRecord(
            id=f"page-{w.k2}", org_id=w.org_id, record_name="row", record_type=RecordType.WEBPAGE, external_record_id="x-row",
            external_revision_id=stored_revision, version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.NOTION,
            connector_id=w.k2, mime_type="application/blocks", weburl="https://source.example/row", indexing_status="COMPLETED")

    with org_context.for_org(w.org_id, job="dropped-copies-it"):
        w.ids.append(f"page-{w.k2}")
        await w.graph.batch_upsert_records([page("t1")])
        await w.graph.update_node(f"page-{w.k2}", RECORDS, {"virtualRecordId": "v-old", "hasIndexedCopy": True, "indexingStatus": "COMPLETED"})
        connector = _notion(w)
        processor, events = _entities(w)
        processor.skips_permission_writes = AsyncMock(return_value=False)
        connector.data_entities_processor = processor
        reader = UserConnection(user_id=w.owner2, email=f"{w.owner2}@example.com", token="t", source_user_id="n-u2",
                                source_email=f"{w.owner2}@example.com", workspace_id="ws-1", connected_at=1)
        connector._with_user_grants = AsyncMock(side_effect=lambda rows, _c: rows)
        with acting_as(reader):
            await connector._save_content_records([(page(revision).model_copy(update={"indexing_status": "QUEUED"}), [user_grant(reader)])])
        sent = [e["eventType"] for e in events if e["payload"].get("recordId") == f"page-{w.k2}"]
        assert len(sent) == 1, sent
        doc = await _doc(w, f"page-{w.k2}")
        assert doc["virtualRecordId"] not in (None, "v-old") and not is_searchable_record(doc)
