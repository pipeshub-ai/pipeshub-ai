"""A waiting file keeps its own indexed content when the file it waited for fails.

A file with the same bytes as one that is being indexed waits for it. When that run ends well, the waiting file takes over its index.
When it fails, there is nothing to take over: the waiting file is FAILED with the reason, and what search, the full text and the
grep surface answer for it stays its own earlier content, as after a failed run of its own.

The failed run goes through ``RecordEventHandler.process_event``; the graph store, the vector store (a Qdrant collection of the
test's own) and the three ways to read a file are the real ones. The stored copies are held in memory and laid out on disk as the
storage service does it. Run by ``test_waiting_file_keeps_its_index_real_backends.py`` and, on PostgreSQL,
``postgres/test_waiting_file_keeps_its_index_pg.py``.

Environment: the store's own variables, QDRANT_IT_HOST and QDRANT_IT_PORT (REST).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    OriginTypes,
    ProgressStatus,
)
from app.core import org_context
from app.exceptions.indexing_exceptions import (
    DocumentProcessingError,
    PasswordProtectedError,
)
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.models.entities import FileRecord, RecordType
from app.modules.indexing.connector_off_events import note_run_checksum
from app.modules.retrieval import retrieval_service as retrieval
from app.services.graph_db.common.record_visibility import PENDING_VIRTUAL_RECORD_ID
from app.services.messaging.kafka.handlers import record as record_module
from app.services.vector_db.membership import (
    reset_membership_context,
    resolve_virtual_record_state,
    set_membership_context,
    vector_point_payload,
)
from app.services.vector_db.models import CollectionConfig, VectorPoint
from app.utils import fetch_full_record
from tests.integration import (
    test_duplicate_copies_found_by_real_search_e2e as real_search,
)
from tests.integration.real_graph import connect_arango, connect_neo4j
from tests.support import it_backends
from tests.support.record_handler import make_record_handler

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORDS = CollectionNames.RECORDS.value
COMPLETED, QUEUED, FAILED = ProgressStatus.COMPLETED.value, ProgressStatus.QUEUED.value, ProgressStatus.FAILED.value
NOW = 1_700_000_000_000
SAME_BYTES = "5" * 32
EARLIER, OWN, NEW = "the other file's earlier text", "its own text", "the new text"
WORDS = {EARLIER: "zebraearlier", OWN: "zebraown", NEW: "zebranew"}
logger = logging.getLogger("waiting-file-keeps-its-index")


def _named(answer: object) -> list[str]:
    text = json.dumps(answer, default=str)
    return [name for name, word in WORDS.items() if word in text]


class World:
    """``first`` is being indexed with new bytes and fails; ``waiting`` was saved with the same bytes and waits for it."""

    config_service = MagicMock(get_config=AsyncMock(return_value={}))

    def __init__(self, graph: IGraphDBProvider, vectors: Any, home: str) -> None:  # noqa: ANN401
        run = uuid.uuid4().hex[:10]
        self.graph, self.vectors = graph, vectors
        self.org, self.collection = uuid.uuid4().hex[:24], f"waitingfile_{run}"
        self.reader, self.drives = f"reader-{run}", {"first": f"drive1-{run}", "waiting": f"drive2-{run}"}
        self.ids = {"first": str(uuid.uuid4()), "waiting": str(uuid.uuid4())}
        self.copies: dict[str, dict[str, Any]] = {}
        # What the real-search helpers read of their own world.
        self.search = real_search._World(
            graph=graph, vectors=vectors, collection=self.collection, pipeline=MagicMock(), org_id=self.org, owner1="", owner2=self.reader,
            nobody="", k1="", k2="", home=home, with_entities=False,
        )

    async def get_record_from_storage(self, virtual_record_id: str, org_id: str, **_: object) -> dict[str, Any] | None:
        assert org_id == self.org
        return self.copies.get(virtual_record_id)

    async def set_up(self) -> None:
        g, stamps = self.graph, {"createdAtTimestamp": NOW, "updatedAtTimestamp": NOW}
        key = f"key-{self.reader}"
        await self.vectors.create_collection(self.collection, CollectionConfig(embedding_size=real_search.DIM, enable_sparse=True))
        await g.batch_upsert_nodes([{"id": self.org, "name": "o", "accountType": "individual", "isActive": True, **stamps}], CollectionNames.ORGS.value)
        await g.batch_upsert_nodes([{
            "id": key, "userId": self.reader, "orgId": self.org, "email": f"{self.reader}@example.com", "fullName": "r", "isActive": True, **stamps,
        }], CollectionNames.USERS.value)
        await g.batch_upsert_nodes([{
            "id": drive, "orgId": self.org, "name": "Drive", "type": "Drive", "appGroup": "Google Workspace", "scope": "team", "isActive": True, **stamps,
        } for drive in self.drives.values()], CollectionNames.APPS.value)
        await g.batch_create_edges([{
            "from_id": self.org, "from_collection": CollectionNames.ORGS.value, "to_id": drive, "to_collection": CollectionNames.APPS.value,
            "createdAtTimestamp": NOW,
        } for drive in self.drives.values()], CollectionNames.ORG_APP_RELATION.value)
        await g.batch_upsert_records([FileRecord(
            id=self.ids[who], org_id=self.org, record_name=f"{who}.txt", record_type=RecordType.FILE, external_record_id=f"ext-{self.ids[who]}",
            version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id=self.drives[who], mime_type="text/plain",
            is_file=True, extension="txt", size_in_bytes=64, indexing_status=QUEUED,
        ) for who in self.ids])
        # The reader has the waiting file only.
        mine = {"from_id": key, "from_collection": CollectionNames.USERS.value, **stamps}
        await g.batch_create_edges([{**mine, "to_id": self.drives["waiting"], "to_collection": CollectionNames.APPS.value, "syncState": "COMPLETED",
                                     "lastSyncUpdate": NOW}], CollectionNames.USER_APP_RELATION.value)
        await g.batch_create_edges([{**mine, "to_id": self.ids["waiting"], "to_collection": RECORDS, "role": "OWNER", "type": "USER"}],
                                   CollectionNames.PERMISSION.value)
        self.search.ids = [self.org, key, *self.drives.values(), *self.ids.values()]

    async def write(self, who: str, **fields: object) -> None:
        assert await self.graph.update_node(self.ids[who], RECORDS, fields)

    async def stored(self, who: str) -> dict[str, Any]:
        return await self.graph.get_document(self.ids[who], RECORDS, raise_on_error=True)

    async def index(self, who: str, text: str) -> str:
        """An earlier run ended well: the record is COMPLETED on a copy and points of ``text``. Returns the virtual record id."""
        vrid = str(uuid.uuid4())
        await self.write(who, indexingStatus=COMPLETED, hasIndexedCopy=True, virtualRecordId=vrid, md5Checksum=uuid.uuid4().hex)
        await self.write_points(who, vrid, text)
        self.store_copy(who, vrid, text)
        return vrid

    async def write_points(self, who: str, vrid: str, text: str, *, record: object = None, shared_with: Sequence[str] = ()) -> None:
        """``shared_with``: the other files that name the id. ``record``: the one a run has in hand, for an id no record names now."""
        state = await resolve_virtual_record_state(self.graph, vrid, current_record=record, org_id=self.org)
        assert sorted(state.connector_ids) == sorted({self.drives[w] for w in (who, *shared_with)})
        tokens = set_membership_context(state.connector_ids, state.record_group_ids, state.root_record_group_ids)
        try:
            await self.vectors.upsert_points(self.collection, [VectorPoint(
                id=str(uuid.uuid4()), dense_vector=real_search.QUERY_VECTOR, sparse_vector=real_search.SPARSE,
                payload=vector_point_payload({
                    "virtualRecordId": vrid, "blockId": f"b{block}", "blockIndex": block, "orgId": self.org, "isBlockGroup": False,
                    "blockType": "text", "isBlock": True,
                }, f"{WORDS[text]} block {block}"),
            ) for block in range(2)])
        finally:
            reset_membership_context(tokens)

    def store_copy(self, who: str, vrid: str, text: str) -> None:
        blocks = BlocksContainer(blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data=WORDS[text])])
        self.copies[vrid] = {
            "id": self.ids[who], "org_id": self.org, "record_name": f"{who}.txt", "record_type": "FILE", "virtual_record_id": vrid,
            "virtualRecordId": vrid, "mime_type": "text/plain", "block_containers": blocks.model_dump(mode="json", exclude_none=True),
        }
        folder = os.path.join(real_search._records_dir(self.search), self.drives[who], vrid)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"record_{vrid}.json"), "w", encoding="utf-8") as out:
            json.dump({**self.copies[vrid], "blocks": [{"index": 0, "data": WORDS[text]}]}, out)

    async def run_of_first_fails(self, error: Exception, *, next_can_be_sent: bool) -> None:
        handler = make_record_handler()
        handler.event_processor.graph_provider = self.graph
        handler.event_processor.processor.sink_orchestrator = None
        handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://connectors.example"}})

        async def read_then_failed(_event: dict[str, Any], **_: object) -> AsyncIterator[Any]:
            """The run has the bytes and their checksum, and ends with ``error``: only then does its end speak for the files that wait."""
            note_run_checksum(self.ids["first"], SAME_BYTES)
            raise error
            yield

        handler.event_processor.on_event = read_then_failed
        if not next_can_be_sent:
            handler.producer.send_event = AsyncMock(side_effect=ConnectionError("broker down"))
        payload = {
            "recordId": self.ids["first"], "orgId": self.org, "recordName": "first.txt", "mimeType": "text/plain", "extension": "txt",
            "connectorName": Connectors.GOOGLE_DRIVE.value, "connectorId": self.drives["first"], "origin": OriginTypes.CONNECTOR.value,
            "recordType": "FILE", "version": 1, "is_final_failure": True,
        }
        with (
            patch.object(record_module, "generate_jwt", AsyncMock(return_value="t")),
            patch.object(record_module, "make_api_call", AsyncMock(return_value={"data": b"the new content"})),
            contextlib.suppress(Exception),
        ):
            async for _ in handler.process_event(EventTypes.UPDATE_RECORD.value, payload):
                pass

    async def reads(self) -> dict[str, list[str]]:
        """Whose text the waiting file's reader gets, by each way to read it."""
        retrieval._user_cache.clear()
        retrieval.narrow_access_memo.clear()
        found = await real_search._retrieval(self.search).search_with_filters(queries=["q"], user_id=self.reader, org_id=self.org, limit=50)
        whole = await fetch_full_record._fetch_multiple_records_impl(
            record_ids=[self.ids["waiting"]], virtual_record_id_to_result={}, graph_provider=self.graph, blob_store=self, org_id=self.org,
            user_id=self.reader,
        )
        return {
            "search": _named(found.get("searchResults") or []),
            "full text": _named(whole) if whole.get("ok") else [],
            "grep": [name for name, word in WORDS.items() if await real_search._grep_term(self.search, self.reader, word)],
        }

    async def holds(self, vrid: str) -> tuple[list[str], int, bool]:
        """Who holds ``vrid``, how many points it has, and whether its stored copy is there."""
        flt = await self.vectors.filter_collection(must={"orgId": self.org, "virtualRecordId": vrid})
        page = await self.vectors.scroll(collection_name=self.collection, scroll_filter=flt, limit=100)
        holders = await self.graph.get_records_by_virtual_record_id(vrid, raise_on_error=True)
        return sorted(holders), len(page.points), vrid in self.copies


async def make_world(backend: str, monkeypatch: pytest.MonkeyPatch, home: str) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as cleanup:
        vectors = real_search._qdrant()
        try:
            await vectors.connect()
            await vectors.get_collections()
        except Exception as exc:
            it_backends.unavailable("QDRANT_IT_HOST", exc)
        cleanup.push_async_callback(vectors.disconnect)
        try:
            if backend == "postgres":
                graph = await real_search._connect_postgres(monkeypatch)
            elif backend == "neo4j":
                graph = await connect_neo4j(logger, monkeypatch)
                graph.config_service = World.config_service  # read for the message of a run that is sent
            else:
                graph = await connect_arango(logger, "waiting_file_keeps_its_index")
        except Exception as exc:
            it_backends.unavailable({"neo4j": "NEO4J_IT_URI", "arango": "ARANGO_IT_URL", "postgres": "PG_CORE_URL"}[backend], exc)
        cleanup.push_async_callback(graph.disconnect)
        monkeypatch.setenv("HOME", home)
        world = World(graph, vectors, home)

        async def drop_collection() -> None:
            with contextlib.suppress(Exception):
                await vectors.delete_collection(world.collection)

        cleanup.push_async_callback(drop_collection)
        cleanup.push_async_callback(real_search._remove, world.search)
        with org_context.for_org(world.org, job="waiting-file-keeps-its-index-it"):
            await world.set_up()
            yield world


#: How the run of the first file ends, and whether the next waiting file can be sent for a run of its own.
ENDS = {
    "the file cannot be read": (DocumentProcessingError("cannot be read"), True, FAILED),
    "the file is locked": (PasswordProtectedError("locked"), True, ProgressStatus.PASSWORD_PROTECTED.value),
    "the retries are used up": (TimeoutError("model down"), False, FAILED),
}
CASES = [
    pytest.param(end, indexed, copy_replaced, beside, id=f"{end}, {'indexed' if indexed else 'new'}, {'after' if copy_replaced else 'before'} the copy{', beside' if beside else ''}".replace(" ", "-"))
    for end in ("the file cannot be read", "the retries are used up")
    for indexed in (True, False)
    for copy_replaced in (False, True)
    for beside in (False, True)
]
CASES.append(pytest.param("the file is locked", True, False, False, id="the-file-is-locked"))


async def _until_the_failure(world: World, end: str, *, indexed: bool, copy_replaced: bool, beside: bool) -> tuple[str, str | None]:
    """``copy_replaced``: the run had stored the new text before it failed, the points are still the earlier ones. ``beside``: it was
    writing a replacement copy beside the one the file holds."""
    first = await world.index("first", EARLIER)
    own = await world.index("waiting", OWN) if indexed else None
    if indexed:
        assert await world.reads() == {"search": [OWN], "full text": [OWN], "grep": [OWN]}, "the reader starts with the file's own text"
    replacement = str(uuid.uuid4())
    await world.write("first", md5Checksum=SAME_BYTES, indexingStatus=QUEUED, **({PENDING_VIRTUAL_RECORD_ID: replacement} if beside else {}))
    await world.write("waiting", md5Checksum=SAME_BYTES, indexingStatus=QUEUED)
    if copy_replaced:
        world.store_copy("first", first, NEW)
    error, sent, status = ENDS[end]
    await world.run_of_first_fails(error, next_can_be_sent=sent)
    ended = {who: (await world.stored(who))["indexingStatus"] for who in world.ids}
    assert ended == {"first": status, "waiting": status}, f"both files are to end as {status}: {ended}"
    return first, own


@pytest.mark.parametrize(("end", "indexed", "copy_replaced", "beside"), CASES)
async def test_a_waiting_file_keeps_its_own_content_when_the_file_it_waited_for_fails(
    world: World, end: str, indexed: bool, copy_replaced: bool, beside: bool,
) -> None:
    first, own = await _until_the_failure(world, end, indexed=indexed, copy_replaced=copy_replaced, beside=beside)

    kept = [OWN] if indexed else []
    got, held = await world.reads(), (await world.stored("waiting")).get("virtualRecordId")
    ids = f"the waiting file holds {held}, its own is {own}, the first file's is {first}"
    assert got == {"search": kept, "full text": kept, "grep": kept}, f"the reader of the waiting file gets {got}, expected {kept}; {ids}"
    assert held == own, ids
    for who, vrid in (("first", first), ("waiting", own)):
        if vrid is not None:
            found = await world.holds(vrid)
            assert found == ([world.ids[who]], 2, True), f"holders, points and stored copy of the {who} file's id: {found}; {world.ids}"


@pytest.mark.parametrize(("end", "indexed", "copy_replaced", "beside"), [c for c in CASES if c.values[1] and c.values[0] != "the file is locked"])
async def test_the_reads_tell_the_two_files_apart(world: World, end: str, indexed: bool, copy_replaced: bool, beside: bool) -> None:
    """The control of the test above: were the first file's id written with the failure, these reads would show it."""
    promote = world.graph._promote_queued_copies

    async def with_the_id(updates: list[dict[str, Any]], *args: object, **kwargs: object) -> int:
        vrid = (await world.stored("first"))["virtualRecordId"]
        return await promote([{**u, "virtualRecordId": vrid} for u in updates], *args, **kwargs)

    with patch.object(world.graph, "_promote_queued_copies", with_the_id):
        await _until_the_failure(world, end, indexed=indexed, copy_replaced=copy_replaced, beside=beside)

    got = await world.reads()
    assert (got["search"], got["full text"]) == ([EARLIER], [NEW if copy_replaced else EARLIER]), got


async def test_a_failure_of_a_file_never_indexed_leaves_the_waiting_files_id(world: World) -> None:
    own = await world.index("waiting", OWN)
    for who in world.ids:
        await world.write(who, md5Checksum=SAME_BYTES, indexingStatus=QUEUED)

    await world.run_of_first_fails(DocumentProcessingError("cannot be read"), next_can_be_sent=True)

    stored, got = await world.stored("waiting"), await world.reads()
    ended = (stored["indexingStatus"], stored.get("virtualRecordId"))
    assert ended == (FAILED, own), f"the waiting file ended as {ended}, its own id is {own}; its reader gets {got}"
    assert got == {"search": [OWN], "full text": [OWN], "grep": [OWN]}, got
